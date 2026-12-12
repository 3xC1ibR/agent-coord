---
name: Ribbon Field
colors:
  bg: "#f5f5f4"
  surface: "#ffffff"
  fg: "#18181b"
  fg-muted: "#6a6a71"
  border: "#e4e4e6"
  primary: "#2550d8"
  danger: "#c0392b"
typography:
  body: {fontFamily: system-ui, fontSize: 14px, lineHeight: 21px}
  meta: {fontFamily: system-ui, fontSize: 12px, lineHeight: 18px}
  heading: {fontFamily: system-ui, fontSize: 24px, fontWeight: 600, lineHeight: 30px}
rounded:
  control: 6px
  panel: 10px
spacing:
  small: 8px
  row: 12px
  section: 24px
---

## Overview
Ribbon Field is a persistent workspace for conversations and coordinated agent work.
Its quiet, dense workspace keeps the work prominent. Auxiliary pages such as Usage
and Activity use the same paper, ink, controls and type with more reading room.
The approved conversation composition gives reading and replying a shared measure;
other surfaces retain this contract.

## Colors
`web/tokens.css` is the single canonical token source across the workspace and all
auxiliary pages; `web/theme.css` replaces semantic tokens in dark mode. Use `--paper`,
`--surface`, `--ink`, `--muted`, `--line`, `--accent` and `--danger`, not literal
colors outside token files. Cobalt indicates an action or link, orange attention,
and green an unread response. No decorative color.

## Typography
Use the system font across the strict 7-step type scale (`11px`, `12px`, `13px`,
`14px`, `16px`, `20px`, `24px`) declared in `web/tokens.css`. Titles lead, supporting
copy uses muted ink, and numeric comparisons use tabular figures. Use readable
sentence case and explicit labels.

## Layout
The workspace has navigation, an overview or conversation, and optional context
and pane regions. In the Mac app, a workspace window's header is its title bar: a
40px band holds the window controls, project tabs and header actions, and its empty
space moves the window. Settings and detached conversation windows keep the
standard title bar. Auxiliary pages have a simple title, controls, and centered
content. Activity uses a 1120px content maximum, 24px page spacing, 12px row spacing,
and 8px control gaps. Declare additional module dimensions once as CSS properties.
Narrow layouts stack controls and keep tables in labelled horizontal scroll areas.
Mobile conversations use one 56px header with Back, a single truncated title,
status and thread options. Workspace and conversation tabs return in the overview.
The composer has a short state-aware prompt above one row of attachment, model,
effort and send controls on desktop and mobile. Its width and insets align with the
transcript reading column. Desktop shortcut instructions remain available through
the editor description and tooltip; they do not occupy the prompt. The reading
column is capped at 760px. User messages sit at its trailing edge as restrained
request blocks; assistant responses use the full measure. Tool disclosures use
quiet horizontal rules instead of a filled strip. Message metadata uses the
system font at 12px and code uses the monospace font at 12px. The conversation
heading uses the system font at 18px. Context is a compact reference column: phase
beside its heading, checkpoint summary, a next action only when saved, and the
original request in a closed disclosure. Empty scratchpads start at 80px and grow
on focus; unsaved context-reuse advice does not reserve a section. Sidebar running
work uses a small status mark; the selected thread owns the row emphasis. Mobile
working/input status is explicit text beneath the title, with Stop a distinct
44px control. A running turn has one live indicator: the elapsed-time row beneath
the transcript on desktop, or the status beneath the title on a phone, which then
carries the elapsed time. The transcript says "Working…" only when no start time is
known. Composer and message geometry uses the chat-composition tokens in
`web/styles.css`. Send work, Review and Schedule live in the existing
thread options sheet; reuse their original controls and handlers. Keep 44px touch
targets and a visible send action as drafts grow or the keyboard opens. Mobile
dimensions are declared once in `web/styles.css`.
Jump to latest is an arrow-only 44px button floating above the composer on
desktop and phones. Its anchor never reserves a layout row, and the control
stays clear of the draft and Send. Reaching the latest message hides the button.
Retain the accessible name and tooltip. Mobile error notices occupy a dedicated
row before the transcript, with a 44px dismiss target; they return to the global
notice position in the overview and on desktop. Checkpoint provenance and
actions stay with the context they describe, above the scratchpad; the short
date uses the 12px metadata scale and its precise value is available on focus.
The asks view opens in a workspace dialog and uses the auxiliary-page grammar: a
simple title, sections, and a 760px reading width. Its sidebar entry sits above
the thread list; the dialog fills the screen on narrow layouts. Its dimensions
are declared once in `web/asks.css`.
A conversation's own asks sit in a strip between the conversation and its
composer, with the request area's insets. One line states how many wait; it folds
the strip. One ask is shown in full and the others as their title and meta line
(title alone on a phone, where the strip's height belongs to the open ask).
The strip takes at most 40% of the window height (55% of the conversation on a
phone) and scrolls within that. It is absent when the conversation has no open
asks: nothing about asks sits above the composer then. The conversation's
resolved asks are a section of its side panel, in the panel's own type.
Scheduled prompt actions wrap on desktop and use two columns on narrow screens.
Their `--schedule-gap` (8px) and `--schedule-action-height` (44px) tokens live in
`web/styles.css`; the form's action row stays visible as its body scrolls.
`--schedule-form-inset` (100px) reserves the existing dialog margin, padding and borders.

Conversation controls use one reading measure for the header, transcript,
asks, the live elapsed row and composer; every strip element starts at that
measure's edge and disclosure chevrons trail at its far edge. Context remains a
direct desktop action; window controls and thread management share Thread
actions. Scheduled prompts and attached sidecars also appear as quiet 32px header
marks before Context while the thread has them. Phones show
Back, conversation identity and Thread actions. Composer secondary actions share
More; its original controls appear in a popover on desktop and the existing thread
sheet on phones. An ask leads with its question, then preset answers and a visible
custom-answer field. The meta line reads Blocking · kind · about N min · asked
N ago, with Blocking first. Unblocks and the rationale stay in view; the rationale
is clamped to two lines and a quiet More opens the rest in place, shown only when
it overflows. Answer is quiet until the field has text, then primary; a review's
Accept is primary and its other outcomes quiet. A structured decision without preset
options is resolved only by Answer, so its Answer is primary from the start and sits
beside More. On phones structured fields stack
in one column. The open ask's custom-answer row stays pinned at the bottom of the
strip while its question and choices scroll above it. The composer's send is quiet
until there is a draft. While the empty overview shows New session, the header's
New session is quiet so one primary action remains. Phone choices use a regular
grid, with a long first choice spanning the row. The active ask scrolls beneath
its stationary fold control; other ask titles stay
visible below it. On wider screens structured fields wrap to their intrinsic control widths and
scroll independently when needed, keeping resolution controls visible. Discuss,
Snooze, Dismiss and an additional structured-answer note share More on each ask.
Shortcut help uses the popover layer so nearby scroll regions cannot clip it.

## Elevation & Depth
Content precedes controls, popovers, dialogs, and notices. Reuse native dialogs for
deliberate destructive confirmation. Avoid nested cards and unnecessary shadows.

## Shapes
Use the 4-step radius scale (`4px` compact badge/code, `6px` control, `10px` panel,
`999px` pill) from `web/tokens.css`, one-pixel dividers, and simple stroke icons.
Auxiliary report sections use whitespace rather than card outlines.

## Components
| Component | Use |
| --- | --- |
| Permission menu | Provider-supplied session modes as checked menu choices; unavailable native choices remain identified; opening never changes a selection |
| Composer controls | Short prompts with shortcut help on desktop focus and in the accessible description; arrow send and calendar schedule retain accessible names and touch targets |
| Scheduled prompts | A small clock in the chat header appears when the thread has upcoming prompts and opens its scheduled-prompt details in the existing dialog. Repeat is an attribute of a scheduled prompt; reuse native labelled selects and inputs, existing result cards, and quiet Edit, Pause, Resume and Cancel actions |
| Thread group label | Group beside the workspace path opens the existing group assignment editor |
| Quiet button | Refresh, dismiss, secondary actions |
| Primary button | The view's principal action |
| Labelled native inputs | Dates, filters, grouping |
| Table with row links | Comparable records and drilldown |
| Inline status/error | Loading, coverage, retry feedback |
| Response actions | Quiet Copy button on code blocks and selection-only Discuss, preserving drafts and native reading position |
| Inline title edit | Enter or focus leaving the title saves; Escape discards; failures remain visible beside the draft |
| HTML output viewer | Existing file-link action opens a full-height preview using the auxiliary-page dialog pattern; closing preserves the conversation and draft underneath |
| Native confirmation dialog | Clear local Activity history |
| Native update action | The existing update menu stages and applies backend updates; reuse the native confirmation, progress screen and error presentation |
| Available update dialog | Native alert with Install and Skip for Now; show each staged version once per launch, keep skipped updates available from the update menu, and require consent before restarting work |
| Thread options menu | Thread actions on sidebar cards and in the conversation header; the mobile sheet lists the header actions inline |
| Thread list row | List overview (the default layout; the Cards board is retired in favour of List, Focus, Atlas and Dispatcher): one column capped at `--overview-max-width` (1120px, 24px minimum gutters) and shared by its toolbar, sticky section headings and status bar, whose text takes the rows' leading and trailing edges; scrolling a row into view clears the sticky heading. Section headings (16px, phone 17px) have about 24px above and sit above row titles in size; their counts are muted at regular weight, orange only for Attention. Every desktop row uses one grid of cells, one rule per cell: status mark, provider logo, a constant-width title cell (256px; 220px in a column under 960px), a summary cell that starts at the same edge on every row and depth, then stage and age. The title cell holds identity and relationship: the title, and on a second line in 12px muted meta either the agent-family disclosure (a quiet 24px button: chevron and "N agents · N working · 1 needs you", the needs-you part in semibold orange) or "App agent of <supervisor>". The summary cell holds reason and content on one line with an ellipsis: an Attention row's reason label (semibold, in its role colour) then its request; the cell's tooltip carries the full reason and summary. A desktop row is 36px, or 48px only when the title cell has a relationship line. Stage and age are 12px muted meta with tabular figures on the title line; unread is carried by the title weight and the status mark. Provider logos are drawn in one muted ink and told apart by shape; colour in a row belongs only to its status mark, reason label and counts. Every Attention row has a label: a request label, Stalled for a stalled app agent, or Unread result in the darker green of the unread role at a lighter weight. Below a 720px column the cells stack: the title alone on its line (with the age and, on a phone, the options glyph), an app agent's supervisor as a 12px muted line beneath it, then the reason and summary, led by a family's disclosure. A phone row ends its first line with the age and the options glyph (a 44px target overlapping the row padding); its second line runs to the 16px right inset. Every Attention reason and request clamps to two lines; Pinned, Working, Quiet and Idle summaries to one. Marks share one weight in a 16px column and differ in shape: an 8px orange dot needs you, a 7px red diamond failed, a 10px cobalt arc on a faint ring works (static under reduced motion), an 8px green dot is an unread result; an app agent's mark sits on its family line, a finished one as a 6px open muted ring, so the leading column holds only top-level threads. Rows show at most one primary triage action: Dismiss for sticky requests or Mark read for unread informational updates; on hover it joins Close and options in place of the stage only. Attention orders stakes-first (blocking asks, approvals, failures and stalls before reviews before informational updates); reading an informational reply clears it, while sticky blockers stay until resolved or dismissed. App agents start collapsed beneath their current supervisor at each depth; expanding a branch survives refresh. An app agent enters Attention on its own row only when it fails, stalls or needs a permission approval, and that row names its supervisor; its questions and checkpoint requests stay with its supervisor. Sections are Pinned, Attention, Working, Idle and Quiet, each shown only when it holds threads; Quiet starts folded: its heading is the disclosure (title, muted count, then a trailing chevron, so the title keeps the headings' leading edge, and the whole heading band is the target), opening it survives refresh within the view, and its threads that run, fail, stall or need the user still appear in Working or Attention; a fully empty active view (List, Focus or Atlas) shows the shared empty overview: "Nothing open in <project or group>" (20px semibold, or "No conversations match these filters"), then New session (primary), Send work and Show N closed (quiet; only when the project has closed threads), aligned with the list's leading edge, with its dimensions in tokens.css, and the folded empty-thread control follows Quiet; a pinned thread or app agent appears only in Pinned. The row menu adds Dismiss from Attention and Mark as read under the same rules as the row action, and Close; live approvals and blocking questions resolve only by answering |
| Placement control | Now, Later and Closed as a segmented control on a tinted track: the selected segment is filled (surface in light; just above the track with a hairline edge in dark) with ink at weight 600; the others are muted at weight 400 without an outline. In the inbox toolbar the lone All tab omits its count when there are no groups, the new-group action reads "+ Group", and a 20px hairline separates the group scope from placement |
| Agent tree subagent card | A provider's own subagent uses the agent tree card with a dashed `--line` border (dashed `--accent` when selected or running), "Subagent · <role>" in place of the model, and "Read only" in the footer. It opens its provider transcript; the composer is absent and a closing notice says who can message it. Its connector is solid: the parent supervises it. Closing it in Ribbon Field never stops it. |
| Agent tree connector | Solid for delegated agents; dotted from a source conversation to its fork, using the existing connector color. In the List overview, a solid `--hover-line` family line runs from the supervisor through each app agent's status mark |
| Agent family breadcrumb | Multi-agent families keep a single root-titled conversation tab (`root_thread_id`) and show an inline `Root › Lead › Specialist ▾` switcher in the conversation header; the side panel never auto-expands over the conversation when switching threads |
| Closed agent in the tree | Family counts include only open descendant agents, excluding the supervisor. Closed descendants stay hidden by default; Show closed reveals them as 40px provider icons with title tooltips, and a click or Enter opens their cards in place. Minimize folds them again. A directly opened historical agent keeps its ancestor path visible; the root and selected agent always show their cards. A supervisor with no open descendants has no header family switcher |
| Role designation | A user-named role beside a conversation's metadata, muted 11px semibold, placed like the Dispatcher designation |
| Stopped conversations | Quiet status-bar count of the user's Stops; a native dialog lists each with its supervising agent, all checked, before Release |
| Asks view | Sidebar entry with an open count, red when an ask is blocking (single entry point; duplicate footer `?` icon removed). Rows lead with the title; kind, effort, age, asking thread, state and the link follow as muted meta. Every row has an answer field in view with primary `Answer` beside it; pressing `Enter` or clicking `Answer` resolves the ask with the typed text, while `Shift+Enter` or quiet `Discuss in thread` posts a non-resolving comment or focuses the asking conversation. Preset option/affirm buttons resolve with the typed text as note, followed by `Discuss in thread`, `Snooze` and `Dismiss` as quiet text controls. Red marks only the Blocking group and the sidebar count; overdue and stale use the attention colour, and resolved outcomes stay muted. Groups use plain headings and one-pixel dividers, not cards. The view's name and wording live only in the copy block of `web/asks.js` |
| Conversation asks | The asks view's rows above the composer, without the thread name: open asks only, with the Blocking flag in red on the row. Unfolded while an ask waits; the user's fold is kept per conversation. One ask shows in full, the first in order unless the user opens another by its title; the rest show their title. Folded, the summary line carries the blocking count and the first ask's title. No card, no heading: dividers and the summary line only |
| Resolved asks in the side panel | A section of the thread context panel after the scratchpad: the panel's heading, then each resolution as its title, a muted outcome line (resolution, kind, time) and its answer or note. The ten most recent; a muted line says when earlier ones are in the asks view. Absent when the conversation has none |
| Navigation toggle count | The sidebar entry's count pill on the corner of the navigation toggle, ringed in the paper colour, only while the navigation is closed (a phone, or a collapsed sidebar); red when an ask is blocking. The toggle's name and action do not change |
| Agent Coord system row | A runtime-generated prompt (message delivery, subscription event, inbox wake, automatic continuation) in a conversation: one muted row in the tool-row grammar with an icon, "Agent Coord message from <sender>" or the prompt's title, its kind and time. Mouse hover or a tap opens a popover with the readable details; the exact prompt is a closed disclosure inside it. A prompt whose messages already have cards is not shown; each card keeps it as a closed Delivered prompt disclosure |
| Watchdog alert card | A runtime alert about an app agent (stalled, needs approval, turn failed) is a received message card under the agent's linked name. Its line leads with the alert's title in semibold attention orange, or failure red, mixed toward ink for 4.5:1 on the card tint, then the agent, its wait and queued work, then the detail. Opened, the title leads the first line with the state and wait, then reminders and owned work. Guidance and the recovery command sit in a closed Guidance disclosure, and the JSON in a closed Event JSON disclosure. Without a card it is an Agent Coord event row whose popover links the agent. Unreadable or misrouted alert text shows as written |
| Title band | Mac workspace windows: native window controls centered on the project tab labels; the sidebar, a collapsed header and the compact header start clear of them |

## Do's and Don'ts
Never use UI eyebrow labels. Do not invent percentages or time-spent estimates
from visits. Show missing data as unknown, not zero. Keep focus visible, text
wrappable, light/dark states legible, and controls usable by keyboard and touch.
Do not add global style overrides for a local report.

## Conceptual model
A thread is the durable conversation. Projects, domains and groups organize
threads. Every thread belongs to one top-level Project independently of its
working directory. Project tabs and badges use that membership. The thread menu
offers Move to project for immediate organization, and Move working directory
for changing where execution runs. A new conversation has a Folder control above the draft; choosing its working
directory preserves the active Project and leaves the model controls readable. The sidebar Project selector continues to switch Projects. Legacy Groups
remain a separate attribute. Activity is a retrospective view of recorded interactions with those
threads: messages, visits, returns and answered decisions. It is not a productivity
score. A visit is a foreground interaction or return; background restores and
agent output are not human visits. An unfinished visit is not a no-message visit.
Restored foreground exposures are raw system observations; deliberate interaction
starts a separate human visit. Background restoration creates neither.
Filtering and grouping change the view; reviewing creates an ordinary conversation
with a fixed snapshot of the selected period. Clearing history affects the local
activity ledger, not the conversations.
An ask is an item an agent addresses to the user: a decision, action, approval,
review or request. The user resolves an ask in the asks view or in its own
conversation; resolving it tells the asking thread. The conversation shows a
second view of the same asks, not another object. An ask belongs to its thread
but is not a thread state.
Quiet is a saved attribute of a thread, changed from the thread options menu.
A quiet thread does not notify or enter Attention for ordinary results. It does
for failures, stalls, approvals, blocking questions and checkpoints that need the
user. Otherwise it is listed in Working while it runs and in Quiet afterwards.
An app agent is a conversation Ribbon Field started for another one; the user and
other agents can message it. A subagent is a helper a provider started inside one
of its own conversations. Only that conversation can message it, so Ribbon Field
shows its transcript read-only beneath its parent, open while it works and closed
once it finishes. It is never a top-level thread.
A reply is the user's own words about an open ask. It is a message in the asking
conversation that names the ask, not a resolution: the ask stays open and shows
the last reply. Text typed on an ask is a reply when sent alone and the note when
a resolution is chosen.

## Motion and states
Reuse the existing control transitions and honor reduced motion. Loading and
errors use honest inline copy. An empty filtered period explains the lack of
records and leaves filters available. Review actions stay disabled until a
successful query establishes a cutoff.

## Signature details
Neutral paper and ink, restrained cobalt links/actions, thin separators, compact
system typography, and a dark workspace sidebar are the existing signatures.

## Decision log
| Date | Decision | Reason |
| 2026-12-12 | A provider's own subagent (Codex, Claude Code, Antigravity) stands beneath the conversation that spawned it as a dashed read-only card; rows, the sidebar and the breadcrumb name it Subagent, counts read "1 agent · 2 subagents", and the header's origin line reads "Subagent of <parent> · Read only" | Codex subagents that registered themselves stood as empty top-level threads and opened to a blank view. A subagent cannot be addressed, so it must not look like an app agent, which can. Finished subagents close and stay behind Show closed. |
| 2026-12-12 | With no project open, a workspace that already has projects or conversations shows "Choose a project" with the host's projects as quiet choices; the first-run explanation appears only in an empty workspace | A phone whose saved projects failed to restore showed first-run onboarding above Pinned threads. |
| 2026-12-10 | The List's Quiet section starts folded behind its heading, and fold controls keep keyboard focus across repaints | Background threads (scheduled writers, daily agents) are rarely opened yet took a row each below Idle; escalations already reach Working and Attention, so the folded section hides only what needs nothing. |
| 2026-12-10 | Watchdog alerts (stalled, unattended approval, failed turn) render as attention-coloured event cards with folded guidance instead of raw JSON | A supervisor's conversation showed each stall or approval alert as its coordination envelope; the alert, the agent and its wait were not scannable. |
| 2026-12-09 | A structured decision without options keeps a primary Answer beside More in the conversation strip; the pinned resolution row carries the row's bottom spacing | A 17-field `--fields-json` ask showed no Submit: the strip hid the reply row that held the only Answer. With the rationale open, content also showed beneath the pinned row, and on a phone a press after typing shrank the strip under the pointer. |
| 2026-12-09 | An empty overview states what is empty and offers New session, Send work and closed history; a running turn shows one Working indicator | An empty Project showed a blank canvas, and the transcript, timer and phone status repeated "Working" up to three times. |
| 2026-12-09 | Conversation chrome reduced to Context and Thread actions, composer secondary tools under More, asks on the reading measure with one primary action per state | A blind design-hill-climb (Round 0 Overall 5.70) found a crowded icon header, a composer with dead "Not configurable" text and an ask strip on three near-miss edges with a competing white Answer. |
| 2026-12-08 | Top-level Project membership is independent of execution folders; reuse the thread menu and labelled native select | Keep each thread in one Project while agents work across folders and repositories. |
| --- | --- | --- |
| 2026-12-08 | Conversation family counts match Overview: open descendants only, with closed history hidden until requested | Historical agents and the supervisor inflated counts; explicit historical navigation retains the path back to the supervisor. |
| 2026-12-08 | A Project-scoped parent retains its complete family count and opens the Conversation tree across Project boundaries | Inline rows retain exclusive Project membership; family counts use the existing global inventory. |
| 2026-12-01 | The inbox row Dismiss button and the row menu share one dismissible rule; list row metrics live in tokens.css | Phone rows keep triage actions in the menu, so a narrower menu rule would hide Dismiss there; the token file is the single source of dimensions |
| 2026-11-25 | Inbox rows follow one cell rule: identity and relationship in the title cell, reason and content in a summary cell on one edge | Summaries started at three edges, the family control pushed some further, and the supervisor line floated alone in the summary column |
| 2026-11-25 | Inbox rows draw provider logos in muted ink, label every Attention row, and fit Pinned through Quiet above the desktop fold | Coloured logos competed with the attention colour, the unread result row had no stated reason, and the denser layout had pushed Quiet below the fold at 1440×900 |
| 2026-11-25 | The List overview uses a measured column, label-first rows and a compact phone toolbar | The first thread sat below 41% of a phone screen and 21% of the desktop window; the reason for a request was read fourth, and actions erased it on hover |
| 2026-11-25 | Canonical `web/tokens.css` (7 type sizes, 4 radii, zero literal drift), bundled `dist/app.css` + `dist/app.js`, `List` default (`Cards` retired), stakes-first `Attention` with smart auto-clear on read, `Enter`-to-resolve Asks (`Shift+Enter` / `Discuss in thread`), cross-repo groups, and root-thread tabs with inline Agent Breadcrumb | Consolidate visual tokens, eliminate the 51-script startup waterfall and multi-endpoint conversation open fan-out, remove duplicate triage friction, and keep multi-agent navigation calm without auto-popping the side panel. |
| 2026-11-25 | Restore the arrow-only jump-to-latest control above the composer on every viewport | The user preferred its original placement after using the new chat layout. |
| 2026-11-25 | Approved chat composition: aligned reading and composing, quiet task chrome, compact reference context | User approved integration after reviewing the alternatives. Narrow phones retain title space and allocate a layout row for alerts. |
| 2026-11-24 | A Pinned section leads the inbox; inbox row menus offer Dismiss from Attention and Mark as read; a phone opens a conversation on the conversation, not the agent tree | The owner expected pins at the top regardless of state, had no way to dismiss or read from an inbox row, and had to close the tree sheet to read a thread with agents |
| 2026-11-24 | The tab dot and the agent tree badge share one needs-you derivation built on the inbox's request rule; closed tree children fold to icons | Dismissing a request left the tree badge and the parent's tab dot orange, and a parent showed orange while working, because three copies derived attention differently |
| 2026-11-24 | Runtime-generated prompts render as Agent Coord system rows with a popover, or fold into the matching message card | Deliveries and subscription events appeared as user bubbles of raw JSON beside their own cards; they are not the user's words |
| 2026-11-22 | Upcoming chat prompts use a clock in the header and the existing details dialog | Keep the conversation readable while preserving prompt details and scheduling actions |
| 2026-11-22 | Every ask has a reply field in view; resolved asks leave the conversation for its side panel | The owner had to copy an ask by hand to say something its buttons did not offer, and wanted no ask history above the composer. The earlier Add note control hid the only free text behind a click. |
| 2026-11-22 | A conversation shows its own asks above its composer, and the navigation toggle carries the open count while the navigation is closed | The owner could not see a thread's asks in the thread, and on a phone the count was inside the drawer. Both are views of existing asks built from the asks view's rows and count, in the existing `asks.js` and `asks.css`. |
| 2026-11-22 | Asks get a primary sidebar entry and a view that replaces the Decisions dialog | The dialog behind the question-mark button went unnoticed. Asks now have kinds and in-place resolutions. The view opens in a workspace dialog with the auxiliary-page grammar, and ships in the existing `asks.js` and `asks.css` so an older backend can serve it before its update is applied. |
| 2026-12-03 | Recurring schedules choose Days with native checkboxes and Active from/Until with native time inputs in the existing form; waiting cards state what holds the prompt | Business-hours jobs stopped waking agents all night, and a prompt held behind a paused queue was invisible. No new surface; the controls appear only for repeats they apply to. |
| 2026-11-24 | Quiet threads get their own List section; app agents reach Attention only on failure, stall or approval, named by supervisor | Background threads (scheduled writers, app agents) stop competing with work that needs the user, without hiding what goes wrong. |
| 2026-11-21 | List inbox starts app-agent families collapsed at every depth | Keep the inbox compact by default while preserving explicit expansion and descendant attention counts. |
| 2026-11-21 | Mobile conversations use a single header and a two-row composer; secondary actions move into thread options | Return reading space from repeated navigation and desktop instructions while preserving the existing actions. |
| 2026-11-12 | List inbox shows app agents beneath their immediate supervisor, expanded by default | Keep parent-child context visible and bring descendant requests to Attention without duplicate rows. |
| 2026-11-08 | Offer available updates through a native Install / Skip for Now dialog | Make updates discoverable while keeping installation explicit and deferral temporary. |
| 2026-11-04 | Apply staged backends through the existing native update menu | One operation owns restart, rollback and guarded continuation, with no new settings surface. |
| 2026-10-28 | Document existing tokens and standalone page grammar | Preserve the current design while adding user-approved Activity. |
| 2026-10-28 | Activity uses shared queries and a shell-owned visit recorder | Comparable reports without duplicated pane counts or inferred attention time. |
| 2026-10-29 | Browser HTML links open an auxiliary output viewer | Let paired phones read agent output using existing typography, colors, and quiet controls. |
| 2026-10-29 | Add a List overview with Attention, Working and Idle rows | Re-entry: replies leave Attention once read, requests stay until resolved, and rows follow the user's own last message. |
| 2026-10-29 | Conversation header lists thread actions in one menu; a main window's title names its active project | Actions remain available in expanded chat, and the thread title already appears in its tab and heading. |
| 2026-10-29 | Direct response actions and title autosave | Reduce friction while preserving drafts, selection and reading position. |
| 2026-10-29 | Simplify composer controls and expose native permission choices | Remove redundant chrome while preserving shortcuts, actual provider modes and group persistence. |
| 2026-10-29 | List overview uses the shared group tabs and Filters | Remove duplicate group navigation; ungrouped threads remain available through the No group filter. |
| 2026-10-30 | Chat agent trees include fork lineage with dotted connectors | Show shared conversation origins without implying supervision ownership. |
| 2026-10-30 | Agents group under their current supervisor; roles and Stop release use existing menu, designation and dialog patterns | Replace a lead without restarting its agents, and release many Stops in one action while supervisors decide what restarts. |
| 2026-10-31 | Scheduled prompts include recurrence and quiet lifecycle actions in their existing form and list | Run recurring jobs without introducing another navigation surface or object. |
| 2026-11-02 | External Codex threads use the existing conversation view with a read-only notice; Continue in browser verifies ownership when requested | Reading saved history does not require execution ownership or an ended-session hook. |
| 2026-11-09 | Mac workspace windows draw the project tabs in the title bar instead of a separate row | The native title only repeated the active project; tabs keep each project's attention badges visible while returning about 40px to the work. |

### Structured ask responses · 2026-12-08

Fields are attributes of an ask in the existing Queue and conversation strip.
Use labelled native inputs, 44 px segmented buttons for compact integer ratings,
and a range with a numeric input for wide ratings. Optional values stay unset
until chosen, and optional ratings can be cleared. Resolved values are plain
definition rows; the existing Answer action commits the form. In a conversation the
structured ask's resolution row stays at the bottom of the strip while its fields
scroll, and stays pinned there when More opens the whole rationale. On a phone, a
press that ends typing keeps the strip's editing height until it is released.
