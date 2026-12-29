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
heading uses the system font at 18px. Context sits beside the conversation or above it
in a compact window. Keep phase beside the heading. Show a stale warning before
the summary and identify a saved instruction and its owner as historical when
newer work exists. Show a current next action only when saved. Keep Original
request closed initially and saved destinations fully visible and selectable.

Load deferred history on demand. Only compact the first entry when it matches
the current, fresh checkpoint exactly. Keep the full entry available on demand.
Preserve visible focus and deliberate scrolling across refreshes. Keep reference
removal secondary and Read replies aloud visibly actionable. Use at least 32px
targets for fine pointers and 44px for touch. Empty scratchpads start at 80px
and grow on focus. Reserve space for context reuse only when advice is saved.

Sidebar running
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
A conversation's Asks control shows its waiting count. The same asks have quiet
markers in the transcript. The Inspector uses the Context column on wide
layouts and opens as a modal bottom sheet on compact layouts. Its queue includes
open, snoozed and recent resolved asks, and one selected ask has room for its
rationale, options and answer. Closing the Inspector returns to the conversation.

The conversation header, transcript, live elapsed row and composer share a
reading measure. Context remains a direct desktop action. Window controls and
thread management share Thread actions. Scheduled prompts and attached sidecars
have quiet header controls when present. On phones, Asks appears beside Thread
actions when the conversation has asks. Composer secondary actions share More.

The Inspector opens with the ask's question and timing, followed by what the
answer unblocks, the full rationale and options. Picking an option enables
Answer, and the user's text becomes its note. Typing without a selected option
accepts a custom answer. The answer and its controls stay visible below the
scrolling rationale, options and structured fields. More offers a quote or comment,
timing controls and dismissal. In both layouts, approval and review buttons
name their outcomes. Enter in the note moves focus to the first outcome and
leaves the decision open. On wide touchscreens, docked response controls and
request titles keep 44px targets. The Inbox and Queue retain their global
attention counts.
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
| Permission menu | Show the next-message choice and list a different current native mode when reported. Preserve provider order, names, descriptions and restrictions. Keep an unavailable request checked and show the provider’s reason. Use a leading check for selection and a separate inset outline for keyboard focus. Keep targets at least 44px high. Anchor compact drafts above the toolbar and restore focus to the visible opener on Escape. Navigation never saves. Reveal an obscured choice before accepting a fresh press. Keep save failures and the retry choice visible. |
| Composer controls | Short prompts with shortcut help on desktop focus and in the accessible description; arrow send and calendar schedule retain accessible names and touch targets |
| Draft images | Pair each image or loading label with its filename and a separate removal button at least 44px square. Stack files on narrow screens and scroll the tray independently in short windows. Highlight the file whose removal button has keyboard focus or pointer hover. Prefer keyboard focus when they differ. For Enter or Space, require the same focused button with a reachable center at press and release. After removal, keep focus on a remaining file or the editor. |
| Conversation references | Anchor the @ picker above the draft. Outline and tint the entire active row. Keep each target at least 44px high. Pair a thread title with Now, Later or Closed and show its folder, provider and ID. Lead with the filename and emphasize the directory suffix that distinguishes matching names. Show the workspace when the footer cannot identify it. Keep focus in the editor. Reveal an offscreen choice or a replacement after a search refresh before accepting it with a fresh Enter or Tab press. |
| Conversation search | In Focus and Atlas, pair each conversation with its matching passages. Stack them under the title on narrow screens. Keep title matches in the link color and underline them. Give the title and each message separate links at least 44px high, with visible focus. Identify matches in conversation details. Show the search scope, saved history and coverage exceptions beside the result count. Distinguish the best message excerpts from additional conversations. Keep a useful action visible in short windows. After paging or retrying, respect focus that moved during the request. |
| Search scope | Group the native Search in selector with the My messages only checkbox above Focus and Atlas results. Keep the full selected value visible. Give each control an independent target at least 44px high and an inset focus outline. Stack both at full width on narrow phones. Keep the accessible label when the visible caption would crowd the value. A tap on the caption or arrow opens the selector. Only the checkbox row changes the author filter. |
| Desktop command palette | Command-K opens a focused search field above a scrollable list. Keep the active choice visible and distinguish duplicate thread titles with aligned folder names. Preserve full paths in accessible names and tooltips. Limit matches to 60 and keep message search separately reachable. Inset a lone search choice like a command. Show arrow guidance only for multiple choices and Return guidance only while the query has focus. If loading fails, keep commands usable and let Tab reach Retry. Retry only on request. Escape returns focus to the opener. |
| Filtered List | State how many threads were found, including folded matches. Show search scope separately. Keep section counts on disclosures and in accessible headings. For a single ordinary section, omit a repeated visible count on success. Highlight matches with semibold text on a neutral background and underline them in forced colors. Label saved passages and keep urgent requests visible. Opening a row goes to its thread. Preserve the desktop grid except for saved passages in columns from 720px to under 960px, where up to two lines run under the title and relationship. On touch screens keep rows at least 44px tall and give options a separate 44px square. On phones reclaim the mark column when no visible row needs it. Keep local matches and prior pages on failure with Retry beside the explanation. Offer Edit search and Clear search for a completed empty search. Preserve filters and any focus the reader moved during lookup. |
| Composer message options | Anchor the desktop popover to More and keep the focused row in view after a resize. Give each action at least 44px. Show when Queue delivers, give Send quietly a 48px switch row with its next-message scope, and explain unavailable review settings. Use ellipses for dialogs. Escape dismisses the popover first and restores focus to More. Schedule into a new conversation until creation assigns a real recipient. |
| Slash suggestions | Keep the draft visible and focus in the editor. Pair command syntax with its effect and stack them on narrow screens. Use rows of at least 44px, outline the active option, and mark the current model separately. Give full access and thread closure a warning symbol and an explicit consequence. When scrolling hides a choice, Enter or Tab first reveals it. Require a fresh press to choose it. |
| Scheduled prompts | A small clock in the chat header appears when the thread has upcoming prompts and opens its scheduled-prompt details in the existing dialog. Repeat is an attribute of a scheduled prompt; reuse native labelled selects and inputs, existing result cards, and quiet Edit, Pause, Resume and Cancel actions |
| Schedule editor | Identify the destination by its thread title or exact ID. Place the prompt and workspace beside timing on wide screens. On phones show timing immediately after the prompt and workspace, followed by model, reasoning and Full access for new threads. Keep the focused field in view on resize and respect deliberate scrolling. Give each control at least 44px of height. |
| Schedule review | Keep the zoned first run, recurrence and actions visible while the form scrolls. Use the same local clock format for the first run and active hours in the preview. Mark missing or equal time fields and link the correction to them. Allow overnight ranges. Give weekdays one native check each. State the actual late start deadline and what happens to missed runs. |
| Thread group label | Group beside the workspace path opens the existing group assignment editor |
| Empty workspace and project chooser | After the last project closes, keep the chooser available until the person selects a project. Show up to eight eligible projects in host order with exact paths. For equal names, emphasize the distinguishing directory beside the name. Keep each choice at least 44px tall. Use two columns in short, wide windows with keyboard order across each row. Give Open project a comfortable reach on first-use phones. Keep conversation actions separate. Without a selected project, the shortcut to choose one for Send work focuses the first choice or Open project without selecting or sending. |
| Send work dialog | Give the request editor the full available width. Show each conversation title with its excerpt and any queue or reopen consequence. Use an arrow for a suggestion and a check for a confirmed choice. Keep the selected destination beside the action. Resume matching returns to automatic suggestions. For a new conversation, show the project and keep Change beside the heading. Use targets at least 36px high for fine pointers and 44px for touch. |
| Send work submission | Show Enter beside the enabled action only when it submits from the focused editor. Cancel an interrupted press or one whose destination changed. Show the service error under the failed destination with a retry action specific to that route. Preserve the draft and reuse the request ID for an unchanged retry. Clear stale failure details when the request or destination changes. |
| New Session draft | Place the working folder and instructions above the editor with permission feedback alongside or below. Keep initial focus on the message. Center the writing area on desktop and portrait tablets, capped at 760px. On phones, grow the draft upward and keep Send above the keyboard. Show the effort value in the toolbar and identify inherited choices in the menu and accessible name. If creation succeeds but sending fails, preserve the draft and lock the settings tied to the new thread. |
| Working folder | In the New Session browser dialog, focus the editable host path. Show its full value below the field when it overflows. Pair each suggested folder name with its path, stacking the two on phones. Mark the existing folder as Current and highlight the exact input match independently. Keep Cancel and Use folder reachable while the list scrolls. After a failed check, keep the path editable and offer Try again until the user edits or selects a path. |
| Thread instructions | In New Session, open Instructions beside the folder control. Put the native Agent selector first when available, then System instructions and the provider explanation. List folder rules separately. Show the UTF-8 count from 80% of the limit. Keep errors by their fields and distinguish focus from validation. Keep Clear, Cancel and Save reachable while fields scroll. Save updates the draft and stays disabled while a choice is incompatible or text exceeds the limit. Cancel preserves the original draft. Clear immediately removes the agent and instructions from the draft and leaves the message intact. The trigger summarizes the selection. Incompatible settings block sending. The selection locks when the thread starts. Choose file uses the current device. Mac file path loads a file on the host. Folder rules start folded. |
| Bound instruction viewer | Open the fixed settings beside the workspace path or in the compact Thread actions sheet. Identify the agent and system instructions, including when either is absent. In short landscape views, place No agent beside the explanation when it fits. Preserve literal text and indentation on a selectable, keyboard-scrollable reading surface with a progress cue. Keep Close and the 44px New draft action reachable. Name the settings copied into the unsent draft and preserve the provider and exact values. Dismissal restores focus. Discard late results after navigation or a newer request. |
| Provider agent picker | Keep a native Agent selector with a minimum 44px target. Preserve the provider’s order, spelling and values. Distinguish No agent from an agent named None. Show the selected name in full, wrap long names and show Project or Personal with the description when supplied. Explain how to refresh an empty list. A missing saved agent stays visible until explicitly replaced or removed. Keep the instructions text during recovery. |
| Model menu | Group models by provider and keep the heading visible while scrolling. Give each choice at least 44px of height. Use a leading check for selection and a separate outline for keyboard focus. Label the inherited choice “Follow configuration” and show its model only when known for the provider and folder. Keep the empty value distinct from an explicit model. Preserve the focused choice through catalog updates when it still exists. |
| Effort menu | Show “Follow configuration” with the known level in secondary text, separate from fixed levels. Mark selection with a check and keyboard focus with an outline. Allow at least 44px per choice. Keep the focused option visible during catalog updates, including the empty value. Keep focus on the button while saving unless the person moves elsewhere. |
| Settings navigation | Keep Settings and Done visible. Use a section list on wide screens and a native jump menu on phones. Land headings below the sticky header. Preserve deliberate scrolling and never move focus back after the user moves on during a save. |
| Settings values | Identify which devices or new drafts each setting affects. Keep saved choices visible when a provider is unavailable. On phones put Permissions before model refresh in reading and keyboard order. Show the last applied threshold on invalid input. Clear only the resolved failure after a successful retry. Keep Mac-managed Speech fields read-only on remote devices even while loading or after failure. |
| Quiet button | Refresh, dismiss, secondary actions |
| Primary button | The view's principal action |
| Labelled native inputs | Dates, filters, grouping |
| Table with row links | Comparable records and drilldown |
| Inline status/error | Loading, coverage, retry feedback |
| Response actions | Quiet Copy button on code blocks and selection-only Discuss, preserving drafts and native reading position |
| Message Copy | A muted Copy icon (`--message-copy-icon`) follows each request's and response's time, or its delivery status on an outgoing message, in one `.message-footer` row; it stays when a same-minute time is hidden. It copies a response's Markdown source or a request's displayed words, shows a check mark for 1.5 seconds and reports failures through the error notice. On coarse pointers its 44px target overhangs the row's margins rather than spacing messages apart. Messages take no press, hold or callout gestures: native selection and Discuss stay intact |
| Inline title edit | Enter or focus leaving the title saves; Escape discards; failures remain visible beside the draft |
| HTML output viewer | Existing file-link action opens a full-height preview using the auxiliary-page dialog pattern; closing preserves the conversation and draft underneath |
| Native confirmation dialog | Clear local Activity history |
| Native update action | The existing update menu stages and applies backend updates; reuse the native confirmation, progress screen and error presentation |
| Available update dialog | Native alert with Install and Skip for Now; show each staged version once per launch, keep skipped updates available from the update menu, and require consent before restarting work |
| List thread options | Name the conversation above grouped 44px targets. Give Answer priority. Explain unavailable moves alongside the command. Show Working or Needs input when closing would interrupt the turn. Reserve danger styling for Stop and close. Keep compact sheets dismissible with a separate close button or a backdrop tap. Match keyboard order to the rows, scroll focused commands into view and restore focus on dismissal. |
| Desktop conversation header actions | Show the thread name and state at opening. Group 44px commands by purpose. Distinguish moving to Later from scheduling a return. Explain unavailable actions, automatic closure on success and immediate interruption. Keep keyboard focus visible during navigation. Suppress activation of fully hidden commands and restore focus on dismissal. |
| Mobile conversation actions | The header and More open the same sheet in an existing conversation. Keep the conversation name, state and dismiss button visible while commands scroll. Give each target at least 44px. Separate Later from return scheduling and explain unavailable actions. Distinguish cancelling automatic closure from interrupting work. Place message tools alongside thread commands in wide views. Ignore hidden commands and stale key releases after a change. Return focus to the opening control. |
| Mobile Open conversations | In List overview up to 720px wide, show project tabs in saved order, including an open Scratchpad. Indent the displayed child under its root and distinguish their states. Selecting the row opens the displayed conversation. Align Close with the root and label it Close tab when only one tab remains. Closing removes the tab and preserves work and drafts. Done dismisses the sheet. Give selection and Close separate targets of at least 44px with an 8px gap. Keep names and status current, preserve visible keyboard focus and deliberate scrolling, and ignore stale presses. |
| Thread preview | Hover or focus a conversation to preview it. Alt+Down enters the preview. Peek on touch opens it pinned. Keep the current user action ahead of routine progress and suppress stale instructions. Show blocked agents and current requests near the top with a total when other agents exist. View agent previews a child in place. Back returns to the parent. Open thread selects the displayed conversation. Keep 44px targets, visible keyboard focus and deliberate scrolling through updates. Never transfer a press to another action during reflow. Preserve the exact text of wrapped inline code. |
| Thread options menu | Thread actions on sidebar cards and in the conversation header; the mobile sheet lists the header actions inline |
| Focus overview | Keep Attention, Replies to read and Idle in one reading column. Put requests first and group Idle by phase. On wide screens keep state headings and grouping above the scrolling group rows. On phones show state tabs and a group chooser that returns focus on dismissal. Name the active group, domain or workspace. Show counts for the selected state and identify requests that are also unread. |
| Focus actions | Open conversation leads to the request. Keep Mark read, Dismiss and Close distinct. Preserve reading position and focus across refreshes. Reveal an obscured keyboard target before acting on a fresh press. Cancel a stale release and recheck the thread and intended operation before closing it. Keep targets at least 32px for fine pointers and 44px for touch. |
| Thread list row | List overview (the default layout; the Cards board is retired in favour of List, Focus, Atlas and Dispatcher): one column capped at `--overview-max-width` (1120px, 24px minimum gutters) and shared by its toolbar, sticky section headings and status bar, whose text takes the rows' leading and trailing edges; scrolling a row into view clears the sticky heading. Section headings (16px, phone 17px) have about 24px above and sit above row titles in size; their counts are muted at regular weight, orange only for Attention. Every desktop row uses one grid of cells, one rule per cell: status mark, provider logo, a constant-width title cell (256px; 220px in a column under 960px), a summary cell that starts at the same edge on every row and depth, then stage and age. The title cell holds identity and relationship: the title, and on a second line in 12px muted meta either the agent-family disclosure (a quiet 24px button: chevron and "N agents · N working · 1 needs you", the needs-you part in semibold orange) or "App agent of <supervisor>". The summary cell holds reason and content on one line with an ellipsis: an Attention row's reason label (semibold, in its role colour) then its request; the cell's tooltip carries the full reason and summary. A desktop row is 36px, or 48px only when the title cell has a relationship line. Stage and age are 12px muted meta with tabular figures on the title line; unread is carried by the title weight and the status mark. Provider logos are drawn in one muted ink and told apart by shape; colour in a row belongs only to its status mark, reason label and counts. Every Attention row has a label: a request label, Stalled for a stalled app agent, or Unread result in the darker green of the unread role at a lighter weight. Below a 720px column the cells stack: the title alone on its line (with the age and, on a phone, the options glyph), an app agent's supervisor as a 12px muted line beneath it, then the reason and summary, led by a family's disclosure. A phone row ends its first line with the age and the options glyph (a 44px target overlapping the row padding); its second line runs to the 16px right inset. Every Attention reason and request clamps to two lines; Pinned, Working, Quiet and Idle summaries to one. Marks share one weight in a 16px column and differ in shape: an 8px orange dot needs you, a 7px red diamond failed, a 10px cobalt arc on a faint ring works (static under reduced motion), an 8px green dot is an unread result; an app agent's mark sits on its family line, a finished one as a 6px open muted ring, so the leading column holds only top-level threads. Rows show at most one primary triage action: Dismiss for sticky requests or Mark read for unread informational updates; on hover it joins Close and options in place of the stage only. Attention orders stakes-first (blocking asks, approvals, failures and stalls before reviews before informational updates); reading an informational reply clears it, while sticky blockers stay until resolved or dismissed. App agents start collapsed beneath their current supervisor at each depth; expanding a branch survives refresh. An app agent enters Attention on its own row only when it fails, stalls or needs a permission approval, and that row names its supervisor; its questions and checkpoint requests stay with its supervisor. Sections are Pinned, Attention, Working, Idle and Quiet, each shown only when it holds threads; Quiet starts folded: its heading is the disclosure (title, muted count, then a trailing chevron, so the title keeps the headings' leading edge, and the whole heading band is the target), opening it survives refresh within the view, and its threads that run, fail, stall or need the user still appear in Working or Attention; a fully empty active view (List, Focus or Atlas) shows the shared empty overview: "Nothing open in <project or group>" (20px semibold, or "No conversations match these filters"), then New session (primary), Send work and Show N closed (quiet; only when the project has closed threads), aligned with the list's leading edge, with its dimensions in tokens.css, and the folded empty-thread control follows Quiet; a pinned thread or app agent appears only in Pinned. The row menu adds Dismiss from Attention and Mark as read under the same rules as the row action, and Close; live approvals and blocking questions resolve only by answering |
| Atlas overview | Above 720px, pair the map with a named index. Match each domain or group by letter and name. Keep workspace totals distinct from local requests. Show how to enter and move a territory. In short detail views, use lateral space for the phase key and names so readers can trace family lines. Keep a full-size route through the index when marks are close. On phones use List and retain the Atlas preference. |
| Atlas actions | Show on map locates the conversation. Open conversation enters it. Keep the same thread and action focused across refreshes and preserve deliberate scrolling. Fit frames the current view. Reset layout returns to the overview. Preserve manual positions and camera state separately by workspace and grouping. Pin freely starts at the displayed position. |
| List filters | Show active restrictions in labelled rows above arrangement and saved filters. Keep Group distinct from Browse groups and New group. Show the domain toggle state with text and position. Clear filters restores Now and clears restrictions while preserving search and arrangement. Keep the compact trigger reachable during search and distinguish its open and keyboard focus states. Use 44px touch targets. Above a sticky bottom toolbar, use the available safe height. Indicate when more choices remain below. Keep focused controls visible through resizing and respect deliberate scrolling. |
| Placement control | Now, Later and Closed as a segmented control on a tinted track: the selected segment is filled (surface in light; just above the track with a hairline edge in dark) with ink at weight 600; the others are muted at weight 400 without an outline. In the inbox toolbar the lone All tab omits its count when there are no groups, the new-group action reads "+ Group", and a 20px hairline separates the group scope from placement |
| Docked agent tree | Open the family at actual size with the selected conversation visible. Use 14px titles, 13px tasks and aligned trailing states. Indent each generation by 24px, or 16px in a narrow dock. Put the branch chevron and child count below the state. Keep questions and failures readable in short windows. Fit shows the entire family on request. The phone sheet keeps its diagram. |
| Agent tree navigation | Keep Find current and the named attention shortcut stable as titles change. For multiple destinations, the count opens a list with full titles and states. Distinguish identical titles by parent and then by identity. Use 32px minimum targets for fine pointers and 44px for touch at actual size. On refresh, retain visible focus and respect deliberate panning. Cancel a held press if its target changes. |
| Agent tree subagent card | A provider's own subagent uses the agent tree card with a dashed `--line` border (dashed `--accent` when selected or running), "Subagent · <role>" and "Read only". In the dock, append the model when available. The phone sheet shows the role in place of the model. It opens its provider transcript; the composer is absent and a closing notice says who can message it. Its connector is solid: the parent supervises it. Closing it in Ribbon Field never stops it. |
| Agent tree connector | Solid for delegated agents; dotted from a source conversation to its fork, using the existing connector color. In the List overview, a solid `--hover-line` family line runs from the supervisor through each app agent's status mark |
| Agent family breadcrumb | Multi-agent families keep a single root-titled conversation tab (`root_thread_id`) and show an inline `Root › Lead › Specialist ▾` switcher in the conversation header; the side panel never auto-expands over the conversation when switching threads |
| Closed agent in the tree | Family counts include only open descendant agents, excluding the supervisor. Closed descendants stay hidden by default; Show closed reveals them as 40px provider icons with title tooltips, and a click or Enter opens their cards in place. Minimize folds them again. A directly opened historical agent keeps its ancestor path visible; the root and selected agent always show their cards. A supervisor with no open descendants has no header family switcher |
| Dispatcher workspace | Group requests under Needs you, In progress and Results. Use the available width until a conversation opens. Keep activity beside numbered panes on desktop. On phones, start with activity unless a conversation is linked directly. Back returns to the source row. Match Focus and Viewing numbers to pane tabs. Keep Dismiss separate from opening or closing a conversation, with at least an 8px gap and targets of 32px for fine pointers or 44px for touch. Let a wrapped question title use the space below its action. In short windows keep both replies and the latest messages visible. Keep drafts, focus and reading position across updates. Show the intended pane before acknowledging its displayed content. |
| Role designation | A user-named role beside a conversation's metadata, muted 11px semibold, placed like the Dispatcher designation |
| Stopped conversations | Quiet status-bar count of the user's Stops; a native dialog lists each with its supervising agent, all checked, before Release |
| Provider approval | Name the provider and operation above the composer. Keep the reason and exact command, path or input selectable. Summarize fields only when every value survives conversion and keep the original available in a disclosure. Keep decisions in provider order. Distinguish one use, the current turn and the current session. Keep the session grant secondary. Explain when Cancel also interrupts Claude. Require an explicit decision. Use 44px touch targets, visible keyboard focus and a scrolling review area for long input. Let the whole panel scroll when space is too short for the actions. |
| Provider questions | Show each prompt above its controls. Use radios for one fixed choice and checkboxes for several. Keep an optional custom answer with multiple choices when allowed. A single suggestion fills the editable field below it. Show a check only for an exact match. Mask secret text. In longer forms, mark unanswered prompts Required and keep the fields stationary as the marks disappear. Keep the provider, progress and Send together. Enable Send when every question has an answer. Offer Cancel only when the provider allows it. Preserve drafts on retry and keep 44px touch targets and keyboard focus visible while scrolling. |
| Tool input and sign-in | Show the tool’s message above the composer. Keep native choices and typed values in schema order. Name the recipient beside Continue when supplied. On narrow screens put the explanation above the buttons. For sign-in, distinguish the requesting server from the destination host. Open valid HTTP or HTTPS links separately and keep Continue and Cancel independent of the link. Keep 44px touch targets, visible keyboard focus and reachable actions while long fields scroll. Preserve drafts on retry and unrelated updates. Replace stale requests and allow only one pending response per session and request key. |
| Review this request | Focus the heading on open and put the editable review standard first in Tab order. Place the critic settings beside the editor on wide screens and below it on phones. Clear stale model and reasoning choices while loading. Offer Retry on failure and preserve edits. Explain the one-request scope, limits, tool actions and information shared. Keep the footer visible while the body scrolls and use 44px touch targets. Saving leaves the draft unsent. Show Turn off only for an enabled review. Cancel and Escape preserve the previous settings. |
| Asks view | The sidebar opens Queue and shows the open count. Blocking requests come first. Flat rows keep the question, source, timing and consequence visible. One native disclosure opens at a time and preserves drafts. Up and Down move between requests. Right opens a response and Left folds it from the disclosure. Answer or Enter sends text. Shift+Enter or Discuss in thread keeps the request open. Choices accept optional notes. Snooze and Dismiss stay secondary. Use the attention colour for overdue requests. Keep touch links at least 44px square and clear of the disclosure. Copy lives in `web/asks.js`. |
| Queue Snooze | Keep a native selector beside Discuss with a downward chevron and an inset focus ring. Use a 44px minimum target on touchscreens, including those with a mouse. Offer one hour, three hours, tomorrow at 9 am and seven days from today at 9 am local time. When the note contains text, explain that Snooze leaves the draft unsent. Link the explanation to the selector, place it below on phones and let it wrap at larger text sizes. |
| Conversation asks | Count in the conversation header, with the blocking treatment when work is waiting on an answer. A quiet transcript marker opens its ask beside the conversation, or in a bottom sheet on compact layouts. The Inspector shows one ask at a time with its rationale, options, response controls and outcome. In the dock, the selected title expands in place. Up and Down move focus between titles, Home and End reach the first and last, and Enter selects. The compact sheet steps through the same list. |
| Transcript request marker | Place each open request between its surrounding message times. Group requests without both neighbors at the end, with unknown times last. Keep the entire question visible. In wide rows the status sits beside the leading rule, followed by the question and Open. On narrow rows the question spans the first line and wraps above the status and Open. Use a dashed rule for Snoozed. The selected row says Viewing and uses a tinted background. Give keyboard focus its own outline. Each row is one button at least 44px high, with 4px between adjacent buttons. Opening a request preserves the draft and reading position. Return focus to its marker on dismissal. |
| Compact Ask sheet | Cover the composer with a full-width modal sheet. Center the header, request and response on the same measure, capped at `--dialog-md`. For multiple requests the position and open count reveal the list in place. Escape returns from the list to the request. Keep Previous, Next and Close separate with 44px targets. Preserve drafts as the user switches requests or resizes. Keep the response visible below scrolling fields. Label custom answers and optional notes explicitly. Mark required fields in words and align tablet controls at their leading edge. |
| Ask options | Keep More beside the primary response. Open a menu near the button in the dock. In the sheet, reserve a row within the response area or use the side margin in short wide windows. Keep More stationary and the draft visible. With empty input, Quote in thread prepares a draft. With text, Send comment posts immediately and leaves the ask open. Update the name as the user edits. Keep Snooze or Show now second and separate Dismiss last. Dismiss sends any note with the resolution. Escape returns to More. Reopen at the top level. |
| Inspector Snooze | Under More, pair each duration with its local return time. Include the date for later days. Tomorrow and seven days from today return at 9 am. Keep the draft visible and mark typed text as unsent. Back returns to the other commands. In the dock, place the list below More or beside the Inspector, clear of the status bar. Use 36px rows for a fine pointer, 32px where height is limited and at least 44px for touch. In the sheet, group four choices in two columns above the response actions or one column to the side in short wide windows. Keep Close reachable. |
| Navigation toggle count | The sidebar entry's count pill on the corner of the navigation toggle, ringed in the paper colour, only while the navigation is closed (a phone, or a collapsed sidebar); red when an ask is blocking. The toggle's name and action do not change |
| Agent Coord system row | A runtime-generated prompt (message delivery, subscription event, inbox wake, automatic continuation) in a conversation: one muted row in the tool-row grammar with an icon, "Agent Coord message from <sender>" or the prompt's title, its kind and time. Mouse hover or a tap opens a popover with the readable details; the exact prompt is a closed disclosure inside it. A prompt whose messages already have cards is not shown; each card keeps it as a closed Delivered prompt disclosure |
| Stoic wake row | A Stoic task reminder, scheduled job or review that woke the agent uses the Agent Coord system row with its own stroke icon: the source ("Stoic task reminder", "Stoic scheduled job") as the title and the task or job title as its detail. The popover lists the scheduled time, role, status and due date in local time, then a closed Instructions disclosure; record IDs and the JSON context stay in the closed Exact prompt disclosure. Another external assignment is an "External assignment" row, and a delivered scheduled prompt is a "Scheduled prompt" row with a clock whose detail and popover show the words the user scheduled, without the delivery label. None is ever a user message |
| Background activity row | When a thread collapses background activity, each run of consecutive wakes, Agent Coord messages and prompts, silent turns and compactions becomes one muted disclosure row in the tool-row grammar: a kind icon (Stoic bell, message tray, schedule clock, compaction arrows, silent moon, external arrow, or a stack for mixed runs), the event's title or "N background events", a detail naming the event or counting kinds (with "Silent" when the agent finished silently) and the time. Opening it shows the folded content exactly as the unfolded timeline would. The user's own messages and the agent's non-silent replies stay outside these rows |
| Compaction row | A conversation compaction is one tool row: its header carries the token count once; opened, it shows the provider's summary as Markdown in a scrolling area capped at `--compaction-summary-max-height`, or a single explanatory sentence when the provider saved none |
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
conversation; resolving it tells the thread that owns it. The conversation shows a
second view of the same asks, not another object. An ask belongs to its thread
but is not a thread state. An ask filed by a role's holder belongs to the role,
and so to the conversation that holds the role now; while the role has no holder,
the ask names the role and waits for the next one.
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
Collapse background activity is a saved attribute of a thread, changed from the
thread options menu ("Collapse background activity" / "Show background activity").
It changes how the conversation reads on every device, not what happens: wakes,
deliveries, scheduled prompts, silent turns and compactions fold into background
activity rows. Stoic wakes and compaction summaries render as readable rows either way.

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
| --- | --- | --- |
| 2026-12-27 | Retain full directories and distinguish same-name projects at the point of selection. Keep the alternative folder action in view in short, wide layouts. | A shared path prefix can conceal the only difference between two projects. The wider list keeps the complete paths readable while leaving room for the folder action. |
| 2026-12-27 | Explain which settings are fixed in this thread and name the settings carried into a new draft. | A thread can have only an agent or only instructions. The longer action label can wrap on narrow phones, leaving more room for reading than stacked buttons. |
| 2026-12-21 | Keep the thread identity and closure consequences inside the desktop header menu. | All 14 commands fit at 1050×390. The wider menu can cover the draft and Send while open. Compressing four commands into one row made the window action and unavailable Fork harder to read. |
| 2026-12-21 | Pair project and scheduling commands in List options. Keep working directory changes separate. | The shorter menu keeps all fourteen commands visible at 320×568. In short landscape windows, the last action still requires scrolling. |
| 2026-12-21 | Separate inherited and fixed reasoning effort in the composer. | Two choices can mean Medium today. Only the inherited choice tracks later changes. Taller rows cover more of the draft but make touch selection easier. |
| 2026-12-20 | An ask filed by a role's holder belongs to the role: the Queue names and opens the current holder's conversation, and an ask whose role has no holder shows the role name as plain, non-underlined text with "Stale · role has no holder", offers no Discuss in thread, and refuses replies | The user asked that asks follow roles, so a closed holder's open asks remain answerable and withdrawable by its successor and a resolution never wakes the closed conversation. Ordinary agents' asks keep their thread. |
| 2026-12-20 | Separate the configured default from a fixed model in the composer menu. | Selecting either row can show the same model today but only the first follows later configuration changes. Larger targets require more scrolling in short landscape windows. |
| 2026-12-20 | Label the empty choice No agent and include the source of each named agent. | A project agent named None previously looked identical to the empty choice. Allowing names to wrap costs some writing space in landscape. |
| 2026-12-20 | Keep instruction errors beside the affected controls and actions in a fixed footer. | A missing agent can be removed without losing text. A change of draft, provider or folder invalidates a pending lookup. |
| 2026-12-20 | Show suggested working folders alongside direct path entry. | Full paths distinguish folders with the same name. Confirming a folder preserves the project and draft. A canceled lookup cannot change a later choice. |
| 2026-12-20 | Group folder and instructions above a growing New Session editor. | People can check the destination before typing and change the folder without leaving the project. A short initial editor keeps Send close to the message on phones. |
| 2026-12-20 | Place editable suggestions before a full-width answer field and put the instruction beside the prompt. | People can compare suggestions and edit the exact answer they will send. Inline guidance leaves more conversation visible, although long prompts can push it onto another line. |
| 2026-12-20 | Separate provider approval details from the decision buttons and label the duration of each grant. | People can inspect the exact operation before granting access. The extra height on phones keeps the choices reachable and makes the consequences of broader permission easier to compare. |
| 2026-12-20 | Keep the platform picker for Queue Snooze and name the seven-day return time. | The exact interval removes ambiguity about which day the request will return. Showing the draft explanation only while a note is present keeps the other rows compact. |
| 2026-12-20 | Show the exact return time for each Inspector Snooze choice and preserve the current response through Snooze and Show now. | A local date removes the ambiguity of “Next week”. Grouping the choices separately from Approve and Decline makes it easier to defer a request without resolving it. A narrow landscape sheet conveys the unsent state through its accessible description to leave room for the time. |
| 2026-12-20 | Keep secondary ask actions within reach of More and separate dismissal from discussion. | Expanding the response area keeps the question and draft readable on phones. A stationary trigger prevents a second tap from landing on Dismiss. Updating the first command during keyboard edits distinguishes preparing a quote from posting a comment. |
| 2026-12-20 | The compact Ask sheet keeps a request index in its header and pins the response below the question. | Direct selection avoids stepping through a long queue. Covering the composer keeps its Send and More controls out of the response area. Pressing Enter in an approval note moves focus to the first outcome without granting permission. |
| 2026-12-19 | The docked Inspector expands a single request in its request list and labels each outcome. | Keeping the response beside the question reduces the distance between reading and acting. Explicit outcomes prevent a note from approving a request. |
| 2026-12-19 | Queue keeps one response open and marks saved drafts on folded rows. The conversation inspector remains independent. | Repeated answer fields obscured which request blocked work. The source link and disclosure need separate touch targets even when a long title wraps. |
| 2026-12-14 | New threads can carry fixed system instructions and a provider primary agent, chosen in a New Session dialog and shown read-only on bound threads | Instructions become part of the provider's native system or developer prompt, so they cannot change mid-thread without misrepresenting earlier turns; a new thread with the same instructions is the edit path. A blind review moved Agent above the text, replaced the read-only textarea with static text and gave the statusbar label the Permissions button treatment |
| 2026-12-14 | Stoic wakes become system rows; compaction rows show the provider summary once; the thread options menu gains Collapse background activity, saved per thread on the server | Stoic wakes appeared as raw JSON in the user's own message style and compaction rows repeated their token count; the user reads agent threads (Rook, Marshall, Clarke) where wakes, deliveries and silent turns bury their own messages and the agent's replies, and wants the same view on the Mac, browsers, iPad and iPhone. |
| 2026-12-14 | Settings gains an Antigravity section: a checkbox turns automatic compaction on or off and a labelled text field (thousands separators, tabular figures) sets the token threshold, with Use default; validation and save failures appear in the section's status line in the danger color | The threshold is saved on the Mac and shared by every device; existing Settings controls, no new component. Turning compaction off keeps the chosen threshold for when it returns. |
| 2026-12-14 | Whole-message Copy moves from a long-press menu to a quiet icon beside each message's time | The long press suppressed text selection and the selection Discuss action the user relies on; a visible control needs no gesture and leaves native selection alone. Supersedes the 2026-12-13 entry. |
| 2026-12-13 | A long press on a conversation message opens Copy in the thread action menu; touch adds Select text | Phones had no way to copy a whole message: native selection stops at Markdown blocks, and code blocks were the only copy control. Select text restores the selection the press replaces. |
| 2026-12-13 | Conversation asks move into a right-hand Inspector and a modal bottom sheet on compact layouts | The user chose the Inspector so the transcript and composer stay clear while decisions have space for the full rationale. |
| 2026-12-12 | A provider's own subagent (Codex, Claude Code, Antigravity) stands beneath the conversation that spawned it as a dashed read-only card; rows, the sidebar and the breadcrumb name it Subagent, counts read "1 agent · 2 subagents", and the header's origin line reads "Subagent of <parent> · Read only" | Codex subagents that registered themselves stood as empty top-level threads and opened to a blank view. A subagent cannot be addressed, so it must not look like an app agent, which can. Finished subagents close and stay behind Show closed. |
| 2026-12-12 | With no project open, a workspace that already has projects or conversations shows "Choose a project" with the host's projects as quiet choices; the first-run explanation appears only in an empty workspace | A phone whose saved projects failed to restore showed first-run onboarding above Pinned threads. |
| 2026-12-10 | The List's Quiet section starts folded behind its heading, and fold controls keep keyboard focus across repaints | Background threads (scheduled writers, daily agents) are rarely opened yet took a row each below Idle; escalations already reach Working and Attention, so the folded section hides only what needs nothing. |
| 2026-12-10 | Watchdog alerts (stalled, unattended approval, failed turn) render as attention-coloured event cards with folded guidance instead of raw JSON | A supervisor's conversation showed each stall or approval alert as its coordination envelope; the alert, the agent and its wait were not scannable. |
| 2026-12-09 | A structured decision without options keeps a primary Answer beside More in the conversation strip; the pinned resolution row carries the row's bottom spacing | A 17-field `--fields-json` ask showed no Submit: the strip hid the reply row that held the only Answer. With the rationale open, content also showed beneath the pinned row, and on a phone a press after typing shrank the strip under the pointer. |
| 2026-12-09 | An empty overview states what is empty and offers New session, Send work and closed history; a running turn shows one Working indicator | An empty Project showed a blank canvas, and the transcript, timer and phone status repeated "Working" up to three times. |
| 2026-12-09 | Conversation chrome reduced to Context and Thread actions, composer secondary tools under More, asks on the reading measure with one primary action per state | A blind design-hill-climb (Round 0 Overall 5.70) found a crowded icon header, a composer with dead "Not configurable" text and an ask strip on three near-miss edges with a competing white Answer. |
| 2026-12-08 | Top-level Project membership is independent of execution folders; reuse the thread menu and labelled native select | Keep each thread in one Project while agents work across folders and repositories. |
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

Fields are attributes of an ask in the Queue and the conversation Inspector.
Use labelled native inputs, 44 px segmented buttons for compact integer ratings,
and a range with a numeric input for wide ratings. Optional values stay unset
until chosen, and optional ratings can be cleared. Resolved values are plain
definition rows; the existing Answer action commits the form. The Inspector keeps the current answer available while its rationale, options and fields scroll.

### E-ink display · 2026-12-15

For a recognized Palma or a browser opting into E-ink, override the display
without changing saved theme preferences. Use black on white, distinguish
requests by a rule and unread rows by weight and shape, enlarge transcript and
list text, and suppress animation. Retain the same navigation and composer.
