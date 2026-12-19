'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const AgentMessages = require('../plugins/agent-coord/scripts/agent_coord/web/agent-messages.js');
const TURN_WORK_SOURCE = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/turn-work.js"), "utf8");
const source = fs.readFileSync(require.resolve('../plugins/agent-coord/scripts/agent_coord/web/app.js'), 'utf8');
function element(tag, textContent = '', className = '') {
  return {tag, textContent, className, dataset: {}, children: [], listeners: {}, open:false,
    append(...nodes) { for (const n of nodes) this.children.push(...(n.tag === 'fragment' ? n.children : [n])); },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    get childNodes() { return this.children; },
    setAttribute(key, value) { this[key] = value; },
    addEventListener(name, fn) { this.listeners[name] = fn; },
    querySelectorAll() { return descendants(this).filter(n => n.tag === 'details' && n.dataset.id); }};
}
function descendants(el) { return el.children.flatMap(n => [n, ...descendants(n)]); }
function harness(turns, messages = [], storage = new Map()) {
  const timeline = element('main');
  const entries = new Map();
  const state = {selected:'test', detail:{work_thread:{client:'claude'},thread:{turns},coordinationMessages:messages}};
  const ctx = vm.createContext({state, AgentMessages, node:element, $:()=>timeline,
    document:{createElement:element,createDocumentFragment:()=>element('fragment')},
    conversationEntry:id=>{if(!entries.has(id))entries.set(id,{});return entries.get(id);}, sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)},
    messageMarkdown:{render:t=>t}, ChatImageAttachments:{appendPreviews(){}},openAgentMessage(){},focusAgentMessage(){}});
  vm.runInContext(TURN_WORK_SOURCE, ctx);
  vm.runInContext(source.slice(source.indexOf('function itemText('),source.indexOf('function focusAgentMessage(')),ctx);
  return {timeline,state,render:()=>vm.runInContext('renderTimeline()',ctx),storage};
}
const user = {id:'user',type:'userMessage',content:[{type:'text',text:'Do the work'}],timelineAt:100};
const thinking = {id:'thinking',type:'reasoning',summary:['Reasoning details'],timelineAt:110};
const command = {id:'command',type:'commandExecution',command:'run test',aggregatedOutput:'all output',exitCode:1,status:'failed',timelineAt:130};
const answer = {id:'answer',type:'agentMessage',text:'Result',timelineAt:150};
const turn = (status='completed',id='first') => ({id,status,startedAt:100,completedAt:160,items:[user,thinking,command,answer]});
const groups = h => h.timeline.children.filter(n=>n.className==='turn-work');
test('live work and commentary stay visible until the actual turn ends; accessible speaker names remain',()=>{
  const h=harness([turn('inProgress')]); h.render();
  assert.equal(groups(h).length,0);
  assert.equal(h.timeline.children.filter(n=>n.className==='tool').length,2);
  const articles=h.timeline.children.filter(n=>n.tag==='article');
  assert.deepEqual(articles.map(n=>n['aria-label']),['You','Claude']);
  assert.ok(articles.every(n=>n.children.every(c=>c.className!=='speaker')));
  h.state.detail.thread.turns[0].status='completed';h.render();
  assert.equal(groups(h).length,1);assert.equal(groups(h)[0].open,false);
  assert.deepEqual(groups(h)[0].children.slice(1).map(n=>n.dataset.id),['thinking','command']);
  assert.equal(groups(h)[0].children[0].children[1].textContent,'Tool calls · 1');
  assert.equal(groups(h)[0].children[0].children[2]['aria-label'],'Completed');
  const row=groups(h)[0].children[2].children[0];
  assert.equal(row.children[1].textContent,'Terminal');
  assert.equal(row.children[2].textContent,'run test');
  assert.match(row['aria-label'],/failed/);
  assert.match(groups(h)[0].children[2].children[1].textContent,/all output\n\nExit code: 1/);
  assert.equal(h.timeline.children.at(-1)['aria-label'],'Claude');
});
test('each terminal turn has its own group and failed/stopped outcomes and errors stay truthful',()=>{
  const failed={...turn('failed'),error:{message:'Provider failure'}};
  const stopped=turn('interrupted','second');
  const h=harness([failed,stopped]);h.render();
  assert.deepEqual(groups(h).map(g=>g.children[0].children[2]['aria-label']),['Failed','Stopped']);
  assert.ok(h.timeline.children.some(n=>n.textContent==='Provider failure'));
  assert.ok(h.timeline.children.some(n=>n.textContent==='Turn stopped.'));
});
test('sent, received and created cards remain outside Work in their timeline order with links intact',()=>{
  const messages=['sent','received','sent'].map((direction,i)=>({id:i+1,direction,created_at:115+i,body:'Coordination text',
    creation_request_id:i===2?'created':null,counterpart:{session_id:'peer',title:'Specialist',available:true},status:'Sent'}));
  const h=harness([turn()],messages);h.render();
  const cards=h.timeline.children.filter(n=>n.id?.startsWith('agent-message-'));
  assert.equal(cards.length,3);
  assert.deepEqual(cards.map(c=>c['aria-label']),['Message to Specialist','Message from Specialist','Created agent Specialist']);
  assert.equal(descendants(cards[2]).find(n=>n.className==='agent-message-peer').href,'/?message=3#peer');
  assert.equal(descendants(groups(h)[0]).filter(n=>n.id?.startsWith('agent-message-')).length,0);
  assert.equal(h.timeline.children.at(-1)['aria-label'],'Claude');
});
test('nested and outer expansion survive streaming, refreshed history, conversation eviction and page reload',()=>{
  const h=harness([turn('inProgress')]);h.render();
  h.timeline.children.find(n=>n.dataset.id==='command').open=true;
  h.state.detail.thread.turns[0].status='completed';h.render();
  const group=groups(h)[0];assert.equal(group.open,false);
  assert.equal(group.children[2].open,true);
  group.open=true;group.listeners.toggle();h.render();assert.equal(groups(h)[0].open,true);
  h.state.detail.thread.turns=JSON.parse(JSON.stringify([turn()]));h.render();
  assert.equal(groups(h)[0].children[2].open,true);
  const reload=harness([turn()],[],h.storage);reload.render();
  assert.equal(groups(reload)[0].open,true);assert.equal(groups(reload)[0].children[2].open,true);
  groups(reload)[0].open=false;groups(reload)[0].listeners.toggle();reload.render();assert.equal(groups(reload)[0].open,false);
});
test('card-wide message disclosure survives history refresh and reload for short and long messages',()=>{
  for(const body of ['Short reply','Detailed reply\n'.repeat(40)]) {
    const message={id:7,direction:'received',created_at:115,body,status:'Exchange closed',
      counterpart:{session_id:'peer',title:'Specialist',available:true}};
    const h=harness([turn()],[message]);h.render();
    const card=()=>h.timeline.children.find(n=>n.id==='agent-message-7');
    const click=()=>card().onclick({button:0,target:{closest:()=>null}});
    click();card().children[0].listeners.toggle();h.render();
    assert.equal(card().children[0].open,true);
    const reload=harness([turn()],[message],h.storage);reload.render();
    assert.equal(reload.timeline.children.find(n=>n.id==='agent-message-7').children[0].open,true);
    click();card().children[0].listeners.toggle();h.render();
    assert.equal(card().children[0].open,false);
  }
});
test('unknown or missing turn status does not prematurely hide activity',()=>{
  for(const status of [undefined,'queued','inProgress']) {const h=harness([turn(status)]);h.state.detail.thread.turns[0].status=status;h.render();assert.equal(groups(h).length,0);}
});
test('completion event collapses immediately and retains streamed content when the event has no items',()=>{
  const h=harness([turn('inProgress')]);h.render();
  let scheduled=0;
  const ctx=vm.createContext({state:h.state,document:{hidden:false},renderTimeline:h.render,scheduleDetail(){scheduled++;},renderStatus(){}});
  vm.runInContext(source.slice(source.indexOf('function applyEvent('),source.indexOf('let listTimer, detailTimer;')),ctx);
  vm.runInContext('applyEvent({method:"turn/completed",params:{threadId:"test",turn:{id:"first",status:"failed",error:{message:"Failed completion"}}}})',ctx);
  assert.equal(groups(h)[0].children[0].children[2]['aria-label'],'Failed');
  assert.equal(groups(h)[0].children.length,3);
  assert.equal(h.state.detail.running,false);assert.equal(scheduled,1);
});

test('a queued toggle from a background transcript stores expansion under its owning conversation',()=>{
  const h=harness([turn()]);h.render();
  const original=groups(h)[0];h.state.selected='other';h.state.timelineThread=null;h.render();
  original.open=true;original.listeners.toggle();
  assert.ok(JSON.parse(h.storage.get('timeline-disclosures:test')).includes('turn-work:first'));
  assert.equal(h.storage.has('timeline-disclosures:other'),false);
});
test('a streamed chunk re-renders only the changed message, not the whole history',()=>{
  const history=Array.from({length:40},(_,index)=>({id:'t'+index,status:'completed',startedAt:index,completedAt:index+1,
    items:[{id:'u'+index,type:'userMessage',content:[{type:'text',text:'Question '+index}]},{id:'a'+index,type:'agentMessage',text:'Answer '+index}]}));
  const live={id:'live',status:'inProgress',startedAt:50,items:[{id:'u-live',type:'userMessage',content:[{type:'text',text:'Now'}]},{id:'a-live',type:'agentMessage',text:'Par'}]};
  const h=harness([...history,live]);
  h.render();
  const before=h.timeline.children.filter(n=>n.tag==='article');
  h.state.detail.thread.turns.at(-1).items[1].text='Partial';
  h.render();
  const after=h.timeline.children.filter(n=>n.tag==='article');
  assert.equal(after.length,before.length);
  after.slice(0,-1).forEach((node,index)=>assert.equal(node,before[index],'unchanged message '+index+' is reused'));
  assert.notEqual(after.at(-1),before.at(-1));
  assert.equal(after.at(-1).children[0].innerHTML,'Partial');
});
test('a long conversation renders its latest turns first and earlier ones on request',()=>{
  const turns=Array.from({length:50},(_,index)=>({id:'t'+index,status:'completed',startedAt:index,completedAt:index+1,
    items:[{id:'u'+index,type:'userMessage',content:[{type:'text',text:'Question '+index}]},{id:'a'+index,type:'agentMessage',text:'Answer '+index}]}));
  const h=harness(turns);
  h.render();
  const articles=()=>h.timeline.children.filter(n=>n.tag==='article');
  assert.equal(articles().length,80,'the latest 40 turns');
  const control=h.timeline.children[0];
  assert.equal(control.tag,'button');
  assert.equal(control.textContent,'Show 10 earlier turns');
  assert.equal(articles()[0].children[0].textContent,'Question 10');
  control.onclick();
  assert.equal(articles().length,100);
  assert.equal(h.timeline.children.filter(n=>n.tag==='button').length,0);
});
test('a search result in a long conversation renders every turn',()=>{
  const turns=Array.from({length:45},(_,index)=>({id:'t'+index,status:'completed',items:[{id:'a'+index,type:'agentMessage',text:'Answer '+index}]}));
  const h=harness(turns);
  h.state.searchTarget={thread:'test',turn:'t0',item:'a0'};
  h.render();
  assert.equal(h.timeline.children.filter(n=>n.tag==='article').length,45);
});
function recentHarness(total, extra = {}) {
  const turns=Array.from({length:total},(_,index)=>({id:'t'+index,status:'completed',startedAt:index*10+1,completedAt:index*10+5,
    items:[{id:'u'+index,type:'userMessage',content:[{type:'text',text:'Question '+index}]},{id:'a'+index,type:'agentMessage',text:'Answer '+index}]}));
  const h=harness(turns.slice(-40),extra.messages||[]);
  Object.assign(h.state.detail.thread,{view:'recent',earlierTurns:total-40});
  h.complete=turns;
  return h;
}
function withLoader(h, load) {
  const errors=[];
  const ctx=vm.createContext({state:h.state,AgentMessages,node:element,$:()=>h.timeline,
    document:{createElement:element,createDocumentFragment:()=>element('fragment')},
    conversationEntry:id=>(h.entries[id] ||= {}),sessionStorage:{getItem:()=>null,setItem(){}},
    messageMarkdown:{render:t=>t},ChatImageAttachments:{appendPreviews(){}},openAgentMessage(){},focusAgentMessage(){},
    refreshDetail:async()=>{await load();vm.runInContext('renderTimeline()',ctx);},showError:error=>errors.push(error.message)});
  vm.runInContext(TURN_WORK_SOURCE, ctx);
  vm.runInContext(source.slice(source.indexOf('function itemText('),source.indexOf('function focusAgentMessage(')),ctx);
  h.entries={};h.errors=errors;h.render=()=>vm.runInContext('renderTimeline()',ctx);
  return h;
}
test('the recent view counts earlier turns held on the server and loads them on request',async()=>{
  const h=withLoader(recentHarness(65),async()=>{h.state.detail.thread={turns:h.complete};});
  h.render();
  const articles=()=>h.timeline.children.filter(n=>n.tag==='article');
  assert.equal(articles().length,80);
  const control=h.timeline.children[0];
  assert.equal(control.textContent,'Show 25 earlier turns');
  await control.onclick();
  assert.equal(h.entries.test.completeHistory,true,'later reads keep the complete history');
  assert.equal(articles().length,130);
  assert.equal(articles()[0].children[0].textContent,'Question 0');
  assert.equal(h.timeline.children.filter(n=>n.tag==='button').length,0);
});
test('a failed earlier-turn read keeps the recent view and a retryable control',async()=>{
  const h=withLoader(recentHarness(45),async()=>{throw new Error('Refreshing this conversation timed out.');});
  h.render();
  const control=h.timeline.children[0];
  const reading=control.onclick();
  assert.equal(control.disabled,true);assert.equal(control.textContent,'Loading earlier turns…');
  await reading;
  assert.equal(control.disabled,false);assert.equal(control.textContent,'Show 5 earlier turns');
  assert.deepEqual(h.errors,['Refreshing this conversation timed out.']);
  assert.equal(h.timeline.children.filter(n=>n.tag==='article').length,80);
});
test('messages from before the recent turns stay with the earlier turns',()=>{
  const old={id:3,direction:'received',created_at:0.5,body:'Early note',status:'Sent',counterpart:{session_id:'peer',title:'Specialist',available:true}};
  const h=withLoader(recentHarness(41,{messages:[old]}),async()=>{});
  h.render();
  assert.equal(h.timeline.children.some(n=>n.id==='agent-message-3'),false);
  assert.equal(h.timeline.children[0].textContent,'Show 1 earlier turn');
});
test('a shortened tool call offers its full output and loads the complete history',async()=>{
  const shortened={...command,id:'long',aggregatedOutput:'x'.repeat(512),abridged:true};
  const h=withLoader(harness([{...turn(),items:[user,command,shortened,answer]}]),async()=>{
    h.state.detail.thread={turns:[{...turn(),items:[user,command,{...shortened,aggregatedOutput:'x'.repeat(900),abridged:undefined},answer]}]};});
  h.render();
  const rows=()=>descendants(groups(h)[0]).filter(n=>n.tag==='details'&&n.className==='tool');
  const button=row=>row.children.find(n=>n.tag==='button');
  assert.equal(button(rows()[0]),undefined,'complete output has no control');
  const control=button(rows()[1]);
  assert.equal(control.textContent,'Show full output');
  const reading=control.onclick();
  assert.equal(control.textContent,'Loading full output…');
  await reading;
  assert.equal(button(rows()[1]),undefined);
  assert.equal(rows()[1].children.find(n=>n.tag==='pre').textContent.length,'run test\n\n'.length+900+'\n\nExit code: 1'.length);
  assert.equal(h.entries.test.completeHistory,true);
});

test("completed compaction remains visible beside collapsed tool calls", () => {
  const completed = turn();
  completed.items.push({id: "boundary", type: "contextCompaction", detail: "Context changed from 4,000 to 800 tokens."});
  const view = harness([completed]);
  view.render();
  const row = view.timeline.children.find(child => child.dataset?.id === "boundary");
  assert.equal(row.children[0].children[1].textContent, "Conversation compaction");
  assert.match(row.children[0].children[2].textContent, /4,000 to 800/);
  assert.equal(groups(view)[0].children[0].children[1].textContent, "Tool calls · 1");
});

test("deferredTurnWork renders summary immediately and hydrates full items on disclosure open", async () => {
  const deferredTurn = {
    id: "deferred-1",
    status: "completed",
    startedAt: 100,
    completedAt: 160,
    items: [
      user,
      {id: "deferred-work:deferred-1", type: "deferredTurnWork", timelineAt: 110, toolCallCount: 1, workItemCount: 2, unknownToolCount: 0},
      answer,
    ],
  };
  const h = harness([deferredTurn]);
  let fetchedPaths = [];
  const entries = new Map();
  const ctx = vm.createContext({
    state: h.state,
    AgentMessages,
    node: element,
    $: () => h.timeline,
    document: {createElement: element, createDocumentFragment: () => element("fragment")},
    conversationEntry: id => { if (!entries.has(id)) entries.set(id, {detail: h.state.detail}); return entries.get(id); },
    sessionStorage: {getItem: k => h.storage.get(k), setItem: (k, v) => h.storage.set(k, v)},
    messageMarkdown: {render: t => t},
    ChatImageAttachments: {appendPreviews() {}},
    openAgentMessage() {},
    focusAgentMessage() {},
    sessionPath: id => "sessions/" + id,
    api: async path => {
      fetchedPaths.push(path);
      return {turn: turn("completed", "deferred-1")};
    },
  });
  vm.runInContext(TURN_WORK_SOURCE, ctx);
  vm.runInContext(source.slice(source.indexOf("function itemText("), source.indexOf("function focusAgentMessage(")), ctx);
  vm.runInContext("renderTimeline()", ctx);
  assert.equal(groups(h).length, 1);
  assert.equal(groups(h)[0].children[0].children[1].textContent, "Tool calls · 1");
  assert.equal(fetchedPaths.length, 0, "collapsed drawer never fetches full turn items eagerly");
  groups(h)[0].open = true;
  groups(h)[0].listeners.toggle();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(fetchedPaths, ["sessions/test/turns/deferred-1/full"]);
  assert.deepEqual(groups(h)[0].children.slice(1).map(n => n.dataset.id), ["thinking", "command"]);
});
