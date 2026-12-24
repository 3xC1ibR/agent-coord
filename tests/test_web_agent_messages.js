'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const AgentMessages = require('../plugins/agent-coord/scripts/agent_coord/web/agent-messages.js');
const source = fs.readFileSync(require.resolve('../plugins/agent-coord/scripts/agent_coord/web/app.js'), 'utf8');
const sample = values => ({id: 7, direction: 'received', created_at: 1234567890, body: '<script>alert(1)</script>',
  counterpart: {session_id: 'peer id', title: '<b>Validator</b>', available: true}, status: 'Queued for agent', ...values});
function element(tag) {
  return {tag, isConnected: true, children: [], dataset: {}, style: {}, listeners: {}, append(...nodes) { this.children.push(...nodes); },
    setAttribute(key, value) { this[key] = value; }, addEventListener(type, listener) { this.listeners[type] = listener; }};
}
const document = {createElement: element};
// Element.append also accepts strings.
const text = node => typeof node === 'string' ? node : [node.textContent || '', ...(node.children || []).map(text)].join(' ');
const descendants = node => typeof node === 'string' ? [] : [node, ...node.children.flatMap(descendants)];
const withClass = (node, name) => descendants(node).find(n => n.className === name);

test('watchdog preview shows outstanding work and queue age while disclosure preserves the receipt', () => {
  const body = JSON.stringify({source: 'runtime', stage: 'watchdog', classification: 'waiting_for_approval',
    detail: 'Claude is waiting for tool approval.', actionable_inbox_count: 4, oldest_actionable_age_seconds: 1340});
  const card = AgentMessages.card(document, sample({thread_id: 'app-agent-stall:12:2', body}));
  const preview = withClass(card, 'agent-message-preview').textContent;
  assert.match(preview, /waiting for tool approval/);
  assert.match(preview, /4 queued.*oldest 22 min/);
  assert.equal(withClass(card, 'agent-message-body').textContent, body);
  for (const [thread_id, value] of [['other', body], ['app-agent-stall:12:3', '{unparsed']]) {
    const ordinary = AgentMessages.card(document, sample({thread_id, body: value}));
    assert.ok(withClass(ordinary, 'agent-message-preview').textContent.startsWith(value.slice(0, 40)));
  }
});

test('both sides keep identity and link to the same message with safe literal text', () => {
  const visits = [];
  for (const direction of ['sent', 'received']) {
    const card = AgentMessages.card(document, sample({direction}), {open: (...args) => visits.push(args)});
    assert.equal(card.id, 'agent-message-7');
    assert.equal(withClass(card, 'agent-message-body').textContent, '<script>alert(1)</script>');
    assert.equal(withClass(card, 'agent-message-body').innerHTML, undefined);
    const link = withClass(card, 'agent-message-peer');
    assert.equal(link.textContent, '<b>Validator</b>');
    assert.equal(link.href, '/?message=7#peer%20id');
    let prevented = false;
    link.onclick({button: 0, preventDefault() { prevented = true; }});
    assert.ok(prevented);
    link.onclick({button: 0, metaKey: true, preventDefault() { throw Error('modifier click intercepted'); }});
  }
  assert.deepEqual(visits, [['peer id', 7], ['peer id', 7]]);
});

test('agent names replace message eyebrows while accessible direction and creation identity remain', () => {
  const created = sample({direction:'sent', creation_request_id:'creation-key', body:'Initial prompt'});
  const card = AgentMessages.card(document, created);
  assert.equal(card['aria-label'], 'Created agent <b>Validator</b>');
  assert.equal(text(withClass(card, 'agent-message-label')).trim(), '<b>Validator</b>');
  assert.equal(withClass(card, 'agent-message-peer').href, '/?message=7#peer%20id');
  assert.equal(withClass(card, 'agent-message-body').textContent, 'Initial prompt');
  assert.equal(card.id, 'agent-message-7');
  assert.equal(AgentMessages.card(document, {...created, direction:'received'})['aria-label'], 'Message from <b>Validator</b>');
  assert.equal(AgentMessages.card(document, {...created, creation_request_id:null})['aria-label'], 'Message to <b>Validator</b>');
  for (const direction of ['sent', 'received']) {
    const heading = withClass(AgentMessages.card(document, sample({direction})), 'agent-message-heading');
    assert.doesNotMatch(text(heading), /Message (to|from)|Created agent/);
    assert.match(text(heading), /Validator/);
    const icon = withClass(heading, 'agent-message-icon');
    assert.equal(icon.textContent, direction === 'sent' ? '↗' : '↙');
    assert.equal(icon.title, direction === 'sent' ? 'Sent' : 'Received');
  }
  const turns=[{id:'turn',startedAt:1234567900,items:[{id:'later',type:'userMessage'}]}];
  const order = messages => AgentMessages.entries(turns,messages).map(e=>e.message?.id || e.item?.id || 'end');
  assert.deepEqual(order([created]), order([{...created, creation_request_id:null}]));
  assert.equal(AgentMessages.entries(turns,[created])[0].message.id, created.id);
  assert.equal(AgentMessages.entries(turns,[created]).filter(e=>e.message).length,1);
});

test('long message expansion is retained and unavailable peers have no dead link', () => {
  const body = 'Full message\n'.repeat(40);
  const card = AgentMessages.card(document, sample({body, counterpart: {title: 'Elsewhere', available: false}}), {expanded: true});
  assert.equal(withClass(card, 'agent-message-peer').tag, 'span');
  const detail = card.children[0];
  assert.equal(detail.tag, 'details');
  assert.equal(detail.open, true);
  assert.equal(detail.children[1].textContent, body);
});

test('closed status stays inside the collapsed content for both short and long exchanges', () => {
  for (const body of ['Finished.', 'Full message\n'.repeat(40)]) {
    const message = sample({body, status: 'Exchange closed', closed_at: 1234567900});
    const card = AgentMessages.card(document, message);
    const detail = card.children[0];
    assert.equal(detail.tag, 'details');
    assert.equal(detail.open, false);
    assert.equal(detail.dataset.id, 'agent-message:7');
    assert.doesNotMatch(text(detail.children[0]), /Exchange closed/);
    assert.equal(detail.children[1].textContent, body);
    assert.equal(text(detail.children[2]).trim(), 'Exchange closed');
    assert.equal(card.children.length, 1, 'closed status has no visible outer footer');
    detail.open = true;
    assert.doesNotMatch(text(card), /Collapse message/);
    const restored = AgentMessages.card(document, message, {expanded: true});
    assert.equal(restored.children[0].open, true);
  }
});

test('card clicks toggle short and long messages while summaries, links and text selection keep their behavior', () => {
  for (const body of ['Short message.', 'Full message\n'.repeat(40)]) {
    let selection = {isCollapsed: true};
    const doc = {...document, defaultView: {getSelection: () => selection}};
    const card = AgentMessages.card(doc, sample({body}));
    const detail = card.children[0];
    const click = (target = null, extra = {}) => card.onclick({button: 0, target: {closest: () => target}, ...extra});
    assert.equal(detail.open, false);
    click(); assert.equal(detail.open, true);
    click(); assert.equal(detail.open, false);
    for (const target of ['summary', 'a', 'button']) {
      click(target); assert.equal(detail.open, false, 'native summary and link clicks are not toggled twice');
    }
    click(null, {defaultPrevented: true}); assert.equal(detail.open, false);
    click(null, {ctrlKey: true}); assert.equal(detail.open, false);
    click(null, {button: 1}); assert.equal(detail.open, false);
    selection = {isCollapsed: false};
    click(); assert.equal(detail.open, false, 'copying message text does not collapse it');
    assert.equal(detail.children[0].tag, 'summary', 'native keyboard disclosure remains available');
    assert.doesNotMatch(text(card), /Collapse message/);
  }
});

const visibleOrder = (turns, messages) => AgentMessages.entries(turns, messages)
  .filter(e => !e.end).map(e => e.message ? 'card-' + e.message.id : e.item.id);

test('messages stay before a later user turn, including legacy messages without anchors', () => {
  const turns = [{id:'a', startedAt:100, completedAt:140, items:[
    {id:'first-user',type:'userMessage',timelineAt:100}, {id:'first-answer',type:'agentMessage',timelineAt:120}]}];
  const messages = [sample({id:1,created_at:160}), sample({id:2,created_at:170})];
  assert.deepEqual(visibleOrder(turns,messages), ['first-user','first-answer','card-1','card-2']);
  turns.push({id:'b',startedAt:200,items:[{id:'later-user',type:'userMessage',timelineAt:200}]});
  assert.deepEqual(visibleOrder(turns,messages), ['first-user','first-answer','card-1','card-2','later-user']);
});

test('cards interleave with streamed items and keep creation order across turn anchors', () => {
  const turns=[{id:'a',startedAt:100,items:[{id:'user',timelineAt:100},
    {id:'tool',timelineAt:110},{id:'answer',timelineAt:150}]}];
  const messages=[sample({id:1,created_at:90,turn_id:'a'}),
    sample({id:2,created_at:120,direction:'sent',turn_id:'a'}),
    sample({id:3,created_at:130,turn_id:'a'})];
  assert.deepEqual(visibleOrder(turns,messages),['card-1','user','tool','card-2','card-3','answer']);
});

test('late inbox delivery never moves an old message under a newer user prompt', () => {
  const turns=[{id:'a',startedAt:100,items:[{id:'first-user',timelineAt:100}]},
    {id:'b',startedAt:200,items:[{id:'later-user',timelineAt:200}]}];
  const message=sample({id:1,created_at:90,turn_id:'b',direction:'received'});
  assert.deepEqual(visibleOrder(turns,[message]),['card-1','first-user','later-user']);
});

test('partially recoverable history still leaves older cards above a new dated turn', () => {
  const turns=[{id:'legacy',items:[{id:'legacy-user'}]},
    {id:'new',startedAt:'2026-10-08T21:35:00Z',items:[{id:'new-user',type:'userMessage'}]}];
  const messages=[sample({id:1,created_at:Date.parse('2026-10-08T19:39:00Z')/1000})];
  assert.deepEqual(visibleOrder(turns,messages),['legacy-user','card-1','new-user']);
  assert.equal(AgentMessages.entries(turns,messages).filter(e=>e.message).length,1);
});

test('only confirmed wake turns replace the generic wake prompt', () => {
  const item = {type: 'userMessage', content: [{text: 'Check and handle your unread agent-coord messages.'}]};
  const message = sample({started_turn: true, wake_turn_id: 'wake'});
  assert.ok(AgentMessages.isWakePrompt(item, {id: 'wake'}, [message]));
  assert.equal(AgentMessages.isWakePrompt(item, {id: 'other'}, [message]), false);
  assert.equal(AgentMessages.isWakePrompt(item, {id: 'wake'}, []), false);
  assert.equal(AgentMessages.isWakePrompt({...item, content: [{text: 'User task'}]}, {id: 'wake'}, [message]), false);
  const automatic = {...item, content: [{text: '[Automatic Agent Coord inbox wake — not a human message]\n' +
    'Check and handle your unread agent-coord messages. This prompt was generated by the runtime because agent messages are pending.'}]};
  assert.ok(AgentMessages.isWakePrompt(automatic, {id: 'wake'}, [message]));
  assert.equal(AgentMessages.isWakePrompt(automatic, {id: 'other'}, [message]), false);
  assert.equal(AgentMessages.isWakePrompt(automatic, {id: 'wake'}, []), false);
  assert.equal(AgentMessages.isWakePrompt({...automatic, content: [{text: automatic.content[0].text + ' My task.'}]},
    {id: 'wake'}, [message]), false, 'a human message with the same prefix remains visible');
  assert.match(text(AgentMessages.card(document, message)), /Started this turn/);
  assert.doesNotMatch(text(AgentMessages.card(document, sample({}))), /Started this turn/);
});

test('message refresh discards stale responses after switching conversations', async () => {
  let resolve;
  const entry = {}, state = {selected: 'a', detail: {}, conversations: new Map([['a', entry]])};
  const context = {state, isSessionDraft: () => false, conversationEntry: () => entry,
    threadPath: id => 'threads/' + id, api: () => new Promise(done => { resolve = done; }),
    renderTimeline: () => { throw Error('rendered stale conversation'); }};
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf('async function refreshAgentMessages('), source.indexOf('function requestButton(')), context);
  const pending = context.refreshAgentMessages();
  state.selected = 'b';
  resolve({data: [sample({})]});
  await pending;
  assert.equal(state.detail.coordinationMessages, undefined);
});

test('matching message navigation preserves drafts by using existing session navigation', async () => {
  const calls = [], card = {scrollIntoView: () => calls.push('scroll'), focus: () => calls.push('focus')};
  const state = {selected: 'sender'};
  const context = {state, window: {}, document: {getElementById: id => id === 'agent-message-7' ? card : null},
    $: () => ({scrollTop: 42}), select: async id => { calls.push(id); state.selected = id; }, showError: error => { throw error; }};
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf('function focusAgentMessage('), source.indexOf('async function refreshAgentMessages(')), context);
  await context.openAgentMessage('recipient', 7);
  assert.deepEqual(calls, ['recipient', 'scroll', 'focus']);
  assert.equal(state.messageTarget, null);
});

test('an anchored outgoing card cannot jump over an earlier unanchored incoming card', () => {
  const turns=[{id:'a',startedAt:100,items:[{id:'user',timelineAt:100}]}];
  const messages=[sample({id:1,created_at:120}),sample({id:2,created_at:130,turn_id:'a',direction:'sent'})];
  assert.deepEqual(visibleOrder(turns,messages),['user','card-1','card-2']);
});

test('live turn-start events retain timing before the first streamed user item', () => {
  const state={selected:'thread',detail:{thread:{turns:[{id:'old',items:[{id:'old-user'}]}]},
    coordinationMessages:[sample({id:1,created_at:150})]}};
  const context={state,renderTimeline:()=>{},scheduleTimelineRender:()=>{},renderStatus:()=>{}};
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf('function applyEvent('),source.indexOf('let listTimer')),context);
  context.applyEvent({method:'turn/started',params:{threadId:'thread',turn:{id:'new',startedAt:200,items:[]}}});
  context.applyEvent({method:'item/completed',params:{threadId:'thread',turnId:'new',turnStartedAt:200,
    item:{id:'new-user',type:'userMessage',timelineAt:200}}});
  assert.deepEqual(visibleOrder(state.detail.thread.turns,state.detail.coordinationMessages),['old-user','card-1','new-user']);
});

const DELIVERY = '[Automatic Agent Coord message delivery — not a human message]\nHandle the coordination messages supplied here. ' +
  'If their bodies are missing, retrieve them with agent-coord inbox --unread. Delivery receipts are automatic. Reply only when reply_required=true.';
const userItem = text => ({type: 'userMessage', content: [{type: 'text', text}]});
const delivery = (...entries) => userItem(DELIVERY + '\n' + entries.map(entry => JSON.stringify(entry)).join('\n'));
const request = {id: 36798, sender_session_id: 'adjutant', sender_name: 'Adjutant', classification: 'action_required',
  thread_id: 'app-agent-request:stoic-share', reply_required: true, body: 'Save links to **Stoic** from the share sheet.'};
const eventBody = JSON.stringify({event: 'subscription_matched', subscription_id: 'sub-1', mode: 'all', target: 'all',
  outcomes: [{kind: 'turn', session_id: 'worker', turn_id: 't1', state: 'completed',
    checkpoint: {phase: 'validation', summary: 'Share sheet saves links.'}}],
  continuation: 'Review the result.', meaning: 'Turn completion is not assignment completion.'});
const event = {id: 36860, sender_session_id: 'me', sender_name: 'Me', classification: 'action_required',
  thread_id: 'event:sub-1:all', reply_required: false, body: eventBody};

test('runtime-generated prompt families are recognized and human text is not', () => {
  const message = AgentMessages.automaticPrompt(delivery(request));
  assert.equal(message.kind, 'delivery');
  assert.deepEqual(message.entries.map(e => e.id), [36798]);
  assert.equal(AgentMessages.automaticPrompt(delivery(event)).kind, 'event');
  assert.equal(AgentMessages.automaticPrompt(delivery(request, event)).kind, 'delivery');
  assert.equal(AgentMessages.automaticPrompt(userItem(DELIVERY)).kind, 'wake', 'body-free browser delivery');
  assert.equal(AgentMessages.automaticPrompt(userItem('Check and handle your unread agent-coord messages.')).kind, 'wake');
  assert.equal(AgentMessages.automaticPrompt(userItem('Automatic agent-message delivery. Handle the coordination messages supplied with this turn. ' +
    'If their bodies are missing, retrieve them with agent-coord inbox --unread.')).kind, 'wake');
  const continuation = AgentMessages.automaticPrompt(userItem('[Automatic continuation after a Ribbon Field backend update]\n' +
    'Continue the unfinished assignment from the saved conversation.'));
  assert.equal(continuation.kind, 'automatic');
  assert.equal(continuation.title, 'Automatic continuation after a Ribbon Field backend update');
  for (const text of [DELIVERY + '\n' + JSON.stringify(request) + '\nAnd also fix the build.', 'Please fix the build.',
    '[Automatic continuation after a Ribbon Field backend update]', DELIVERY.split('\n')[0] + '\nMy own words',
    DELIVERY + '\n{"id": "not a number"}'])
    assert.equal(AgentMessages.automaticPrompt(userItem(text)), null, text);
  assert.equal(AgentMessages.automaticPrompt({type: 'agentMessage', text: DELIVERY}), null);
});

test('a prompt whose messages all have cards is folded into those cards', () => {
  const prompt = AgentMessages.automaticPrompt(delivery(request, event));
  assert.ok(AgentMessages.represented(prompt, {id: 't'}, [sample({id: 36798}), sample({id: 36860})]));
  assert.equal(AgentMessages.represented(prompt, {id: 't'}, [sample({id: 36798})]), false, 'a missing card keeps the row');
  assert.equal(AgentMessages.represented(prompt, {id: 't'}, []), false);
  const wake = AgentMessages.automaticPrompt(userItem('Check and handle your unread agent-coord messages.'));
  assert.ok(AgentMessages.represented(wake, {id: 'wake'}, [sample({started_turn: true, wake_turn_id: 'wake'})]));
  assert.equal(AgentMessages.represented(wake, {id: 'other'}, [sample({started_turn: true, wake_turn_id: 'wake'})]), false);
  const item = delivery(request);
  const prompts = AgentMessages.deliveredPrompts([{id: 't', items: [userItem('Human words'), item]}]);
  assert.deepEqual([...prompts.keys()], [36798]);
  const card = AgentMessages.card(document, sample({id: 36798, body: request.body}), {prompt: prompts.get(36798)});
  const raw = withClass(card, 'agent-message-raw');
  assert.equal(raw.tag, 'details');
  assert.equal(raw.open, undefined, 'the exact prompt is never the default view');
  assert.equal(raw.children[0].textContent, 'Delivered prompt');
  assert.equal(raw.children[1].textContent, item.content[0].text);
  assert.equal(withClass(AgentMessages.card(document, sample({})), 'agent-message-raw'), undefined);
});

test('subscription event cards read as outcomes with the JSON folded away', () => {
  const card = AgentMessages.card(document, sample({...event, direction: 'sent'}), {titleOf: id => id === 'worker' ? 'Share sheet worker' : null});
  const preview = withClass(card, 'agent-message-preview').textContent;
  assert.equal(preview, 'Subscription matched · Share sheet worker · completed. Share sheet saves links.');
  const body = withClass(card, 'agent-message-body');
  assert.match(text(body), /Share sheet worker.*completed · validation.*Share sheet saves links.*Review the result/s);
  const raw = withClass(body, 'agent-message-raw');
  assert.equal(raw.children[0].textContent, 'Event JSON');
  assert.equal(raw.children[1].textContent, eventBody);
  const timeout = JSON.stringify({event: 'subscription_timeout', outcomes: []});
  assert.equal(withClass(AgentMessages.card(document, sample({...event, body: timeout})), 'agent-message-preview').textContent, 'Subscription timed out');
  const lost = JSON.stringify({event: 'background_work_lost', tasks: [{task_id: 'a1', description: 'Audit the layout'}, {task_id: 'b2'}]});
  assert.equal(withClass(AgentMessages.card(document, sample({...event, body: lost})), 'agent-message-preview').textContent,
    'Background work lost. Audit the layout; b2');
  const unparsed = withClass(AgentMessages.card(document, sample({...event, body: '{broken'})), 'agent-message-preview').textContent;
  assert.equal(unparsed, '{broken', 'unrecognized event text is shown as written');
});

test('uncarded prompts become a marked system row whose popover holds readable details and the exact prompt', () => {
  const item = delivery(request);
  const row = AgentMessages.promptRow(document, AgentMessages.automaticPrompt(item), {time: element('time')});
  assert.equal(row.className, 'agent-coord-row');
  const trigger = withClass(row, 'agent-coord-row-trigger');
  assert.equal(trigger.tag, 'button');
  assert.equal(text(withClass(trigger, 'agent-coord-row-title')).replace(/\s+/g, ' ').trim(), 'Agent Coord message from Adjutant');
  assert.equal(withClass(trigger, 'agent-coord-row-detail').textContent, 'Reply requested');
  assert.match(trigger['aria-label'], /^Agent Coord message from Adjutant · Reply requested/);
  const panel = withClass(row, 'agent-coord-popover');
  assert.equal(panel.hidden, true);
  assert.match(text(panel), /Adjutant.*Action required · Reply requested · Exchange app-agent-request:stoic-share/s);
  assert.equal(withClass(panel, 'agent-coord-body plain').textContent, request.body, 'bodies stay literal text without the renderer');
  assert.equal(withClass(panel, 'agent-message-raw').children[1].textContent, item.content[0].text);
  trigger.onclick({});
  assert.equal(panel.hidden, false); assert.equal(trigger['aria-expanded'], 'true');
  row.listeners.pointerleave({pointerType: 'mouse'});
  assert.equal(panel.hidden, false, 'a tapped or clicked popover stays open when the pointer leaves');
  trigger.onclick({});
  assert.equal(panel.hidden, true); assert.equal(trigger['aria-expanded'], 'false');
  const titles = kind => text(withClass(AgentMessages.promptRow(document, AgentMessages.automaticPrompt(kind)), 'agent-coord-row-title')).trim();
  assert.equal(titles(delivery(event)), 'Agent Coord event');
  assert.equal(titles(userItem('Check and handle your unread agent-coord messages.')), 'Agent Coord inbox wake');
  assert.equal(titles(userItem('[Automatic continuation after a Ribbon Field backend update]\nContinue.')),
    'Automatic continuation after a Ribbon Field backend update');
  const several = AgentMessages.promptRow(document, AgentMessages.automaticPrompt(delivery(request, {...request, id: 2, sender_name: 'Validator', reply_required: false})));
  assert.equal(text(withClass(several, 'agent-coord-row-title')).replace(/\s+/g, ' ').trim(), 'Agent Coord messages from Adjutant and 1 more');
  const large = {...request, body: undefined, body_chars: 24000, retrieve: 'agent-coord message --message-id 36798 --offset 0'};
  delete large.body;
  assert.match(text(AgentMessages.promptRow(document, AgentMessages.automaticPrompt(delivery(large)))), /24,000-character body was not included/);
});

function nativePromptPopover() {
  let timer, open = false;
  const context = vm.createContext({
    setTimeout(callback, delay) { return timer = {callback, delay}; },
    clearTimeout(handle) { if (handle === timer) timer = null; },
  });
  const agentMessagesPath = require.resolve('../plugins/agent-coord/scripts/agent_coord/web/agent-messages.js');
  vm.runInContext(fs.readFileSync(agentMessagesPath, 'utf8'), context);
  const listeners = new Map();
  const view = {
    innerWidth: 1000,
    innerHeight: 800,
    addEventListener(type, listener, capture = false) { listeners.set(type + ':' + capture, listener); },
    removeEventListener(type, listener, capture = false) {
      const key = type + ':' + capture;
      if (listeners.get(key) === listener) listeners.delete(key);
    },
  };
  const nativeDocument = {...document, defaultView: view, createElement(tag) {
    const node = element(tag);
    node.getBoundingClientRect = () => ({left: 12, top: 20, bottom: 40});
    node.offsetWidth = 200;
    node.scrollHeight = 100;
    node.matches = selector => selector === ':popover-open' && open;
    node.showPopover = function () {
      if (!this.isConnected) throw new DOMException('Element is not connected', 'InvalidStateError');
      open = true;
    };
    node.hidePopover = function () {
      if (!this.isConnected) throw new DOMException('Element is not connected', 'InvalidStateError');
      open = false;
    };
    return node;
  }};
  const messages = context.AgentMessages;
  const row = messages.promptRow(nativeDocument, messages.automaticPrompt(delivery(request)));
  return {
    trigger: withClass(row, 'agent-coord-row-trigger'),
    panel: withClass(row, 'agent-coord-popover'),
    listeners,
    enter() { row.listeners.pointerenter({pointerType: 'mouse'}); },
    leave() { row.listeners.pointerleave({pointerType: 'mouse'}); },
    detach() { for (const node of descendants(row)) node.isConnected = false; },
    fireTimer(delay) {
      assert.equal(timer?.delay, delay);
      const {callback} = timer;
      timer = null;
      callback();
    },
  };
}

test('removing the message row before the 280 ms hover timer avoids native popover errors and listeners', () => {
  const popover = nativePromptPopover();
  popover.enter();
  popover.detach();
  assert.doesNotThrow(() => popover.fireTimer(280));
  assert.equal(popover.panel.matches(':popover-open'), false);
  assert.equal(popover.trigger['aria-expanded'], 'false');
  assert.equal(popover.listeners.size, 0);
});

test('the hover timer cannot open a popover whose trigger was removed', () => {
  const popover = nativePromptPopover();
  popover.enter();
  popover.trigger.isConnected = false;
  popover.fireTimer(280);
  assert.equal(popover.panel.matches(':popover-open'), false);
  assert.equal(popover.listeners.size, 0);
});

test('viewport events remove both listeners when a previously opened message row is detached', () => {
  for (const event of ['scroll:true', 'resize:false']) {
    const popover = nativePromptPopover();
    popover.enter();
    popover.fireTimer(280);
    assert.equal(popover.trigger['aria-expanded'], 'true');
    assert.deepEqual([...popover.listeners.keys()], ['scroll:true', 'resize:false']);
    popover.detach();
    popover.listeners.get(event)();
    assert.equal(popover.listeners.size, 0);
    assert.equal(popover.trigger['aria-expanded'], 'false');
  }
});

test('delayed dismissal of a detached message row clears its listeners without calling native hide', () => {
  const popover = nativePromptPopover();
  popover.enter();
  popover.fireTimer(280);
  popover.leave();
  popover.detach();
  assert.doesNotThrow(() => popover.fireTimer(220));
  assert.equal(popover.listeners.size, 0);
  assert.equal(popover.trigger['aria-expanded'], 'false');
});

test('the timeline folds carded prompts, renders other automatic prompts as rows, and passes the exact prompt to cards', () => {
  const start = source.indexOf('function renderTimeline(');
  const body = source.slice(start, source.indexOf('\nfunction ', start + 10));
  assert.match(body, /AgentMessages\.deliveredPrompts\(turns\)/);
  assert.match(body, /prompt: deliveredPrompts\.get\(entry\.message\.id\)/);
  assert.match(body, /AgentMessages\.represented\(automatic, turn, messages\)\) continue;/);
  assert.match(body, /AgentMessages\.promptRow\(document, automatic/);
  assert.ok(body.indexOf('AgentMessages?.automaticPrompt(item)') < body.indexOf('item.type === "userMessage" || item.type === "agentMessage"'),
    'automatic prompts are handled before ordinary user messages');
});

const watchdog = (event, values = {}) => JSON.stringify({event, source: 'runtime', stage: event === 'app_agent_turn_failed' ? 'failed_turn' : 'watchdog',
  session_id: 'child id', turn_id: 'turn-4', incident_id: 12, sequence: 2, url: '/#child%20id',
  guidance: 'Review this exact turn and its last confirmed progress. No reply is required.', ...values});
const stalled = watchdog('app_agent_stalled', {classification: 'stalled', inactivity_seconds: 840,
  detail: 'No provider events for 14 minutes.', actionable_inbox_count: 2, oldest_actionable_age_seconds: 300, user_escalated: true});
const approval = watchdog('app_agent_unattended_approval', {classification: 'waiting_for_approval', inactivity_seconds: 720, sequence: 1,
  detail: 'Claude is waiting for approval: Bash rm -rf build', actionable_inbox_count: 0, user_escalated: false});
const failed = watchdog('app_agent_turn_failed', {classification: 'failed_turn', unrecovered_seconds: 7500,
  detail: 'Provider stream ended unexpectedly.', agent_owned_work: ['2 queued actionable requests', ''],
  recovery: 'agent-coord thread resume --session-id child --expected-turn-id turn-4'});
const childTitle = id => id === 'child id' ? 'Share sheet worker' : null;
const alertCard = (body, options = {}) => AgentMessages.card(document, sample({id: 51, thread_id: 'app-agent-stall:12:2', body,
  counterpart: {session_id: 'child id', title: 'Share sheet worker', available: true}}), {titleOf: childTitle, ...options});

test('stall and approval watchdog cards read as attention events under the linked agent and fold their guidance', () => {
  for (const [body, preview, meta, facts] of [
    [stalled, 'App agent stalled · Share sheet worker · idle 14 min · 2 queued, oldest 5 min. No provider events for 14 minutes.',
      ' · No progress · idle 14 min', '2 queued requests, oldest 5 min · Reminder 2 · The user was also notified'],
    [approval, 'App agent needs approval · Share sheet worker · waiting 12 min. Claude is waiting for approval: Bash rm -rf build',
      ' · waiting 12 min', null]]) {
    const card = alertCard(body);
    assert.match(card.className, /\bagent-message-alert\b/);
    assert.equal(card.dataset.event, JSON.parse(body).event);
    const line = withClass(card, 'agent-message-preview');
    assert.equal(text(line).replace(/\s+/g, ' ').trim(), preview.replace(/\s+/g, ' '));
    const title = line.children[0];
    assert.equal(title.className, 'agent-message-event-title attention');
    assert.equal(title.textContent, JSON.parse(body).event === 'app_agent_stalled' ? 'App agent stalled' : 'App agent needs approval');
    const link = withClass(withClass(card, 'agent-message-heading'), 'agent-message-peer');
    assert.equal(link.href, '/?message=51#child%20id', 'the heading links the watched agent');
    assert.equal(link.textContent, 'Share sheet worker');
    const body_ = withClass(card, 'agent-message-body');
    assert.equal(descendants(body_).some(node => node.tag === 'a'), false, 'the open card does not repeat the agent link');
    const lead = withClass(body_, 'agent-message-outcome');
    assert.equal(lead.children[0].className, 'agent-message-event-title attention', 'an open card keeps the alert title');
    assert.equal(lead.children[0].textContent, title.textContent);
    assert.equal(withClass(body_, 'agent-message-meta').textContent, meta);
    const notes = descendants(body_).filter(node => node.tag === 'p' && node.className === 'agent-message-meta').map(node => node.textContent);
    assert.deepEqual(notes, facts ? [facts] : []);
    const guidance = withClass(body_, 'agent-message-guidance');
    assert.equal(guidance.tag, 'details');
    assert.equal(guidance.open, undefined, 'guidance is folded by default');
    assert.equal(guidance.children[0].textContent, 'Guidance');
    assert.match(guidance.children[1].textContent, /Review this exact turn/);
    const raw = withClass(body_, 'agent-message-raw');
    assert.equal(raw.children[0].textContent, 'Event JSON');
    assert.equal(raw.children[1].textContent, body);
    for (const node of descendants(body_).filter(node => !descendants(raw).includes(node)))
      assert.doesNotMatch(node.textContent || '', /"event"|undefined|NaN/, 'no raw envelope outside the folded JSON');
  }
});

test('a failed-turn alert takes the failure role and shows its owned work and recovery command', () => {
  const card = alertCard(failed);
  const line = withClass(card, 'agent-message-preview');
  assert.equal(line.children[0].className, 'agent-message-event-title failed');
  assert.equal(text(line).replace(/\s+/g, ' ').trim(), 'App agent turn failed · Share sheet worker · unrecovered 2 h 5 min. Provider stream ended unexpectedly.');
  const body = withClass(card, 'agent-message-body');
  assert.equal(withClass(body, 'agent-message-outcome').children[0].className, 'agent-message-event-title failed');
  assert.match(text(body), /Still expected: 2 queued actionable requests\./);
  assert.equal(descendants(withClass(body, 'agent-message-guidance')).find(node => node.tag === 'code').textContent,
    'agent-coord thread resume --session-id child --expected-turn-id turn-4');
});

test('watchdog alerts fall back to their saved text when malformed, misrouted or incomplete', () => {
  for (const [thread_id, body] of [['app-agent-stall:12:3', '{unparsed'], ['event:sub-1:all', stalled],
    ['app-agent-stall:12:4', eventBody], ['app-agent-stall:12:5', watchdog('app_agent_stalled', {source: 'agent'})],
    ['app-agent-stall:12:6', JSON.stringify([1, 2])], ['app-agent-stall:12:7', 'null']]) {
    const routed = AgentMessages.card(document, sample({thread_id, body}));
    assert.doesNotMatch(routed.className, /agent-message-alert/, thread_id);
    assert.equal(withClass(routed, 'agent-message-body').textContent, body, thread_id + ' keeps its exact text');
  }
  const sparse = AgentMessages.card(document, sample({thread_id: 'app-agent-stall:13:1',
    body: JSON.stringify({event: 'app_agent_stalled', source: 'runtime', inactivity_seconds: '840', actionable_inbox_count: 2.5,
      oldest_actionable_age_seconds: -3, sequence: '2', guidance: 7})}));
  assert.equal(text(withClass(sparse, 'agent-message-preview')).trim(), 'App agent stalled');
  const body = withClass(sparse, 'agent-message-body');
  assert.equal(withClass(body, 'agent-message-guidance'), undefined);
  assert.doesNotMatch(text(body).replace(/\{.*\}/s, ''), /undefined|NaN|null/);
  const entry = body => ({id: 60, sender_name: 'Share sheet worker', classification: 'action_required',
    thread_id: 'app-agent-stall:14:1', reply_required: false, body});
  const popover = body => withClass(AgentMessages.promptRow(document, AgentMessages.automaticPrompt(delivery(entry(body)))), 'agent-coord-popover');
  const anonymous = popover(JSON.stringify({event: 'app_agent_stalled', source: 'runtime'}));
  assert.equal(descendants(anonymous).some(node => node.tag === 'a'), false, 'no link without an agent identity');
  assert.match(text(anonymous), /App agent/);
  const unknown = popover(watchdog('app_agent_stalled', {inactivity_seconds: 30}));
  const link = descendants(unknown).find(node => node.tag === 'a');
  assert.equal(link.textContent, 'App agent', 'an agent outside the list keeps its link under a generic name');
  assert.equal(link.href, '/#child%20id');
  assert.match(text(unknown), /idle under 1 min/);
});

test('an uncarded watchdog delivery becomes an event row whose popover links the agent', () => {
  const entry = {id: 52, sender_session_id: 'child id', sender_name: 'Share sheet worker', classification: 'action_required',
    thread_id: 'app-agent-stall:12:2', reply_required: false, body: approval};
  const prompt = AgentMessages.automaticPrompt(delivery(entry));
  assert.equal(prompt.kind, 'event');
  const row = AgentMessages.promptRow(document, prompt, {titleOf: childTitle});
  assert.equal(text(withClass(row, 'agent-coord-row-title')).trim(), 'Agent Coord event');
  assert.equal(withClass(row, 'agent-coord-row-detail').textContent, 'App agent needs approval · Share sheet worker · waiting 12 min');
  const panel = withClass(row, 'agent-coord-popover');
  assert.equal(withClass(panel, 'agent-coord-entry-title').textContent, 'App agent needs approval');
  assert.equal(descendants(panel).find(node => node.tag === 'a').href, '/#child%20id');
  assert.equal(withClass(panel, 'agent-coord-body markdown'), undefined, 'the JSON body is not rendered as prose');
  assert.equal(withClass(panel, 'agent-coord-body plain'), undefined);
});
