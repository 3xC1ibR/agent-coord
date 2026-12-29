"use strict";
const test = require('node:test'), assert = require('node:assert/strict');
const {fieldFromThreads, create} = require('../plugins/agent-coord/scripts/agent_coord/web/atlas.js');
const now = 1800000000000;
const thread = (id, extra = {}) => ({thread_id:id, title:'Thread '+id, project_cwd:'/work', cwd:'/work', attention:'now', status:'idle', response_state:'available', work_phase:'validation', domain:'web', created_at:now/1000-10000, updated_at:now/1000-100, ...extra});
function setup(coarse=true, measure=null) {
  const doc = {activeElement:null, events:{}, addEventListener(type, fn) {this.events[type]=fn;}, removeEventListener(type) {delete this.events[type];}};
  class Element {
    constructor(tag) { this.tagName=tag; this.children=[]; this.attrs={}; this.dataset={}; this.style={}; this.events={}; this.isConnected=true; this.clientWidth=1000; this.clientHeight=700; this.offsetHeight=30; }
    get className() {return this.attrs.class || ''; } set className(value) {this.attrs.class=value;}
    get textContent() {return this.children.map(c=>c instanceof Element?c.textContent:String(c)).join("");}
    set textContent(value) {this.children=[String(value)];}
    get classList() { const read=()=>new Set(this.className.split(/\s+/).filter(Boolean)); return {
      contains:n=>read().has(n), toggle:(n,on)=>{const s=read(); if(on ?? !s.has(n))s.add(n);else s.delete(n);this.className=[...s].join(' ');},
      add:n=>{const s=read();s.add(n);this.className=[...s].join(' ');},remove:n=>{const s=read();s.delete(n);this.className=[...s].join(' ');}}; }
    append(...children) {for(const child of children){this.children.push(child);if(child instanceof Element){child.parent=this;child.isConnected=true;}}}
    replaceChildren(...children) {
      const removing = doc.activeElement && doc.activeElement !== this && this.contains(doc.activeElement);
      for(const c of this.children)if(c instanceof Element)c.isConnected=false;
      this.children=[];
      // Browser blur can run synchronously with the old subtree detached.
      if (removing) {const previous=doc.activeElement;doc.activeElement=null;previous.emit("blur");}
      this.append(...children);
    }
    setAttribute(k,v) {this.attrs[k]=String(v);if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,s)=>s.toUpperCase())]=String(v);}
    getAttribute(k) {return this.attrs[k] ?? null;}
    removeAttribute(k) {delete this.attrs[k];}
    addEventListener(type,fn) {(this.events[type] ||= []).push(fn);}
    emit(type,event={}) {for(const fn of this.events[type] || [])fn({preventDefault(){},stopPropagation(){},...event});}
    matches(selector) {if(selector==='[data-atlas-focus]')return !!this.dataset.atlasFocus;if(selector===':hover')return !!this.hovered;return selector.startsWith('.')?selector.slice(1).split('.').every(n=>this.classList.contains(n)):this.tagName===selector;}
    querySelectorAll(selector) {return this.children.filter(c=>c instanceof Element).flatMap(c=>[...(selector.split(',').some(s=>c.matches(s.trim()))?[c]:[]),...c.querySelectorAll(selector)]);}
    querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
    contains(item) {return this===item || this.children.some(c=>c instanceof Element && c.contains(item));}
    focus() {
      if(doc.activeElement===this)return;
      const previous=doc.activeElement;doc.activeElement=this;previous?.emit("blur");this.emit("focus");
    }
    get clientTop() {return 0;}
    getBoundingClientRect() {return measure?.(this,host) || {left:0,top:0,width:this.clientWidth,height:this.clientHeight,bottom:this.clientHeight};}
    remove() {this.isConnected=false;if(this.parent)this.parent.children=this.parent.children.filter(c=>c!==this);}
    getAnimations() {return [];}
    setPointerCapture() {}
  }
  doc.createElement = tag => new Element(tag); doc.createElementNS = (_,tag) => new Element(tag);
  const observers = [];
  const win = {performance:{now:()=>0},matchMedia:query=>({matches:coarse||query.includes("reduced-motion")}),requestAnimationFrame:fn=>{fn(1000);return 1;},cancelAnimationFrame(){},
    ResizeObserver:class{constructor(fn){this.fn=fn;observers.push(this);}observe(){}disconnect(){this.disconnected=true;}}};
  const data=new Map(), storage={getItem:k=>data.get(k),setItem:(k,v)=>data.set(k,v)};
  const host=new Element('section'), opened=[];
  const ui=create({document:doc,window:win,storage,onOpen:id=>opened.push(id)});
  return {ui,doc,host,opened,data,observers, render:(threads,workspace='/work')=>ui.render(threads,host,{workspace,now})};
}
function sample() {return [thread('working',{status:'running',response_state:'working',work_phase:'implementation'}),
  thread('old',{work_phase:'finished',updated_at:now/1000-4*86400,checkpoint:{phase:'finished',created_at:now/1000-4*86400,summary:'Shipped'}}),
  thread('validator',{checkpoint:{phase:'validation',summary:'Ready for review'}}),
  thread('other',{domain:'backend',project_id:'release',project_name:'Release',work_phase:'finished'})];}
const byAgent=(host,id)=>host.querySelectorAll('.node').filter(n=>n.getAttribute('data-agent-id')===id);

test('live adapter uses runtime phase and attention, preserves group IDs, ignores stale next steps',()=>{
  const source=[thread('parent',{work_phase:'implementation',checkpoint:{phase:'finished',next_actor:'user',next_action:'Old ask'},checkpoint_stale:true}),
    thread('child',{creation_mode:'orchestration',created_by_thread_id:'parent',project_id:'g',project_name:'Launch'}),
    thread('fork',{creation_mode:'fork',created_by_thread_id:'parent'}), thread('hidden',{creation_mode:'orchestration',created_by_thread_id:'absent'})];
  const field=fieldFromThreads(source,{now});
  assert.equal(field.byId('parent').phase,'implementation'); assert.equal(field.needsUser(field.byId('parent')),false);
  assert.equal(field.byId('child').groupId,'g'); assert.equal(field.parent('child').id,'parent');assert.equal(field.parent('fork'),null);assert.equal(field.parent('hidden'),null);
  assert.deepEqual(field.roots().map(a=>a.id),['parent','fork','hidden']);
  const cycle=fieldFromThreads([thread('a',{creation_mode:'orchestration',created_by_thread_id:'b'}),thread('b',{creation_mode:'orchestration',created_by_thread_id:'a'})]);
  assert.equal(cycle.roots().flatMap(a=>[a,...cycle.descendants(a.id)]).length,2);
});
test('rendering uses every filtered record exactly once per visible representation and keeps SVG on updates',()=>{
  const c=setup(), source=sample(), before=JSON.stringify(source);c.render(source);
  assert.equal(c.host.querySelectorAll('.overview-threads').flatMap(g=>g.querySelectorAll('.node')).length,4);
  assert.equal(c.host.querySelectorAll('.cluster').reduce((n,g)=>n+Number(g.getAttribute('data-threads')),0),4);
  const svg=c.host.querySelector('svg');c.render(source.map(t=>({...t,title:t.title+' updated'})));
  assert.equal(c.host.querySelector('svg'),svg);assert.equal(JSON.stringify(source),before);assert.equal(c.observers.length,1);
  c.render([source[0]]);assert.equal(c.host.querySelectorAll('.overview-threads').flatMap(g=>g.querySelectorAll('.node')).length,1);
});
test('phase ruler hover and focus highlight only that cluster and temporarily reveal folded finished agents',()=>{
  const c=setup();c.render(sample());
  c.host.querySelectorAll('.overview-hull').find(n=>n.getAttribute('aria-label').startsWith('Web')).emit('keydown',{key:'Enter'});
  const finished=c.host.querySelectorAll('.phase-entry').find(n=>n.getAttribute('data-band')==='finished');assert(finished);
  const old=byAgent(c.host,'old').at(-1);assert(old.classList.contains('folded-finished'));
  const before=c.host.querySelector('svg').getAttribute('viewBox');finished.emit('pointerenter');
  assert(old.classList.contains('phase-match'));assert(byAgent(c.host,'validator').at(-1).classList.contains('phase-muted'));
  assert(byAgent(c.host,'other').every(n=>!n.classList.contains('phase-match')&&!n.classList.contains('phase-muted')));
  finished.emit('pointerleave');assert(!old.classList.contains('phase-match'));assert(old.classList.contains('folded-finished'));
  c.doc.activeElement=finished;finished.emit('focus');finished.emit('pointerleave');assert(old.classList.contains('phase-match'));
  c.doc.activeElement=null;finished.emit('blur');assert(!old.classList.contains('phase-match'));
  assert.equal(c.host.querySelector('svg').getAttribute('viewBox'),before);
});
test('group switching preserves explicit child groups and restores independent layouts/camera',()=>{
  const c=setup();const source=[thread('parent',{project_id:'one',project_name:'Same'}),thread('child',{creation_mode:'orchestration',created_by_thread_id:'parent',project_id:'two',project_name:'Same'}),thread('unassigned')];c.render(source);
  c.host.querySelector('.overview-hull').emit('keydown',{key:'Enter'});const view=c.host.querySelector('svg').getAttribute('viewBox');
  let select=c.host.querySelector('.clustering').querySelector('select');select.value='group';select.onchange();
  assert.equal(c.host.querySelectorAll('.cluster').length,3);assert.equal(c.host.querySelectorAll('.cluster').reduce((n,g)=>n+Number(g.getAttribute('data-threads')),0),3);
  const groupPositions=[...c.data.entries()].find(([key])=>key.includes('atlas:v1:')&&key.includes('group'));assert(groupPositions);
  select=c.host.querySelector('.clustering').querySelector('select');select.value='domain';select.onchange();
  assert.equal(c.host.querySelector('svg').getAttribute('viewBox'),view);assert.equal(c.host.querySelectorAll('.cluster').length,1);
});
test('selected thread previews use real summaries, and Open conversation uses the existing navigation callback',()=>{
  const c=setup();c.render(sample());c.ui.focusThread('validator');byAgent(c.host,'validator').at(-1).emit('keydown',{key:'Enter'});
  const detail=c.host.querySelector('.atlas-inspector');assert(detail);assert(detail.children.some(n=>n.textContent==='Ready for review'));
  detail.querySelectorAll('button').find(n=>n.textContent==='Open conversation').onclick();assert.deepEqual(c.opened,['validator']);
  c.render([]);assert.equal(c.host.querySelectorAll('.cluster').length,0);assert.equal(c.host.querySelector('.canvas-empty').hidden,false);
  c.ui.destroy();assert.equal(c.host.children.length,0);assert.equal(c.observers[0].disconnected,true);
});

function family() {
  return [
    thread("supervisor", {title:"Dispatch", response_state:"working"}),
    thread("reviewer", {creation_mode:"orchestration",created_by_thread_id:"supervisor",title:"Release review",
      needs_attention:true,attention_reason:"review",checkpoint:{summary:"Reviewed **two sites** and `a_b`.",
        next_actor:"user",next_action:"Approve [the plan](https://example.test)?"}}),
    thread("other", {domain:"storage",title:"Release review"}),
  ];
}
const press = element => {element.focus(); element.onclick();};
const enter = element => {element.focus(); element.emit("keydown",{key:"Enter"});};
function selectValue(element, value) {element.focus(); element.value=value; element.onchange();}
const control = (host,name) => host.querySelectorAll("select").find(e=>e.getAttribute("aria-label")===name);

test("index, map and requests preserve exact identities and independent keyboard actions",()=>{
  const c=setup(), source=family();c.render(source);
  const index=c.host.querySelectorAll(".index-place");
  assert.deepEqual(index.map(e=>e.dataset.domain),["storage","web"]);
  const place=index[1], letter=place.querySelector(".reference").textContent;
  const hull=c.host.querySelectorAll(".overview-hull").find(e=>e.getAttribute("aria-label").startsWith("Web"));
  assert.equal(hull.querySelector(".cluster-label").textContent,letter+" · Web");
  const request=c.host.querySelector(".ask-item");
  assert.equal(request.querySelector(".q").textContent,"Approve the plan?");
  assert.ok(request.querySelector(".from").children.some(n=>typeof n==="string"&&n.startsWith(letter+" · Web")));
  assert.equal(request.onkeydown,undefined,"Enter belongs to the focused button");
  press(request.querySelector(".open"));
  assert.deepEqual(c.opened,["reviewer"]);
  press(request.querySelector(".locate"));
  assert.deepEqual(c.opened,["reviewer"]);
  assert.equal(c.doc.activeElement.dataset.agentId,"reviewer");
  assert.ok(byAgent(c.host,"reviewer").at(-1).classList.contains("highlight"));
  assert.equal(c.host.querySelector(".atlas-inspector"),null);
  press(c.host.querySelector(".family-member"));
  press(c.host.querySelectorAll(".family-member")[1]);
  const detail=c.host.querySelector(".atlas-inspector");
  assert.equal(detail.querySelector(".next-action").textContent,"Approve the plan?");
  assert.equal(detail.querySelector(".summary").textContent,"Reviewed two sites and a_b.");
  press(detail.querySelector(".open"));
  assert.deepEqual(c.opened,["reviewer","reviewer"]);
});

test("requests precede the side index and keep their focused action through reorder and dock changes",()=>{
  const c=setup(false), source=family();
  const additional=["second","third"].map(id=>thread(id,{title:"Release review",needs_attention:true,attention_reason:"review",
    checkpoint:{next_actor:"user",next_action:"Confirm "+id+"?"}}));
  c.render([...source,...additional]);
  const panel=c.host.querySelector(".panel"),first=()=>panel.children[0].className;
  assert.equal(first(),"requests-list");
  assert.equal(panel.querySelectorAll(".ask-item").length,3);
  press(panel.querySelector(".jump-index"));
  assert.equal(c.doc.activeElement,panel.querySelector(".index-place"));
  press(panel.querySelectorAll(".index-place")[1]);
  assert.equal(first(),"requests-list");
  press(panel.querySelector(".jump-index"));
  assert.equal(c.doc.activeElement,panel.querySelector(".index-member"));
  const request=()=>panel.querySelectorAll(".ask-item").find(e=>e.dataset.agentId==="third");
  request().querySelector(".open").focus();
  c.render([additional[1],...source,additional[0]]);
  assert.equal(c.doc.activeElement,request().querySelector(".open"));
  press(c.doc.activeElement);
  assert.deepEqual(c.opened,["third"]);
  selectValue(control(c.host,"Panel position"),"bottom");
  assert.equal(first(),"directory");
  assert.equal(c.doc.activeElement,control(c.host,"Panel position"));
  selectValue(control(c.host,"Panel position"),"right");
  assert.equal(first(),"requests-list");
  press(panel.querySelectorAll(".ask-item").find(e=>e.dataset.agentId==="reviewer").querySelector(".locate"));
  assert.equal(first(),"directory");
  assert.ok(panel.querySelector(".family-panel"));
  press(panel.querySelectorAll(".family-member")[1]);
  assert.equal(panel.children[0].children[0].className,"atlas-inspector");
  assert.deepEqual(c.opened,["third"]);
});

test("detail partitions the ordered queue by identity and keeps every member reachable",()=>{
  const c=setup(false);
  const request=(id,domain,reason,age)=>thread(id,{domain,title:"Shared title",client:"codex",
    needs_attention:true,attention_reason:reason,updated_at:now/1000-age,
    project_name:"Shared group",project_id:domain,checkpoint:{next_action:"Confirm "+id+"?",next_actor:"user"}});
  const source=[request("a","storage","review",4),request("b","web","blocked",2),
    request("c","storage","blocked",1),request("d","web","review",3)];
  const rows=element=>element.querySelectorAll(".ask-item").map(e=>e.dataset.agentId);
  const local=()=>c.host.querySelector(".request-scope.local"),other=()=>c.host.querySelector(".request-scope.other");
  const total=()=>c.host.querySelector(".workspace-total").textContent;
  const place=key=>c.host.querySelectorAll(".index-place").find(e=>e.dataset.domain===key);
  c.render(source);
  assert.deepEqual(rows(c.host),["c","b","d","a"]);
  press(place("web"));
  assert.equal(total(),"4 total");
  assert.equal(c.host.querySelector(".jump-index").textContent,"Members 2 ↓");
  assert.equal(local().querySelector(".scope-name").textContent,"B · Web");
  assert.equal(local().querySelector(".scope-counts").textContent,"2 threads · 2 need you");
  assert.deepEqual(rows(local()),["b","d"]);
  assert.deepEqual(rows(other()),["c","a"]);
  assert.equal(other().querySelector(".scope-name").textContent,"Other domains");
  assert.equal(other().querySelector(".scope-counts").textContent,"2 need you");
  const action=()=>c.host.querySelectorAll(".ask-item").find(e=>e.dataset.agentId==="c").querySelector(".open");
  action().focus();
  source[2].domain="web";c.render(source);
  assert.equal(total(),"4 total");
  assert.equal(c.host.querySelector(".jump-index").textContent,"Members 3 ↓");
  assert.deepEqual(rows(local()),["c","b","d"]);
  assert.equal(c.doc.activeElement,action());
  assert.equal(other().querySelector(".scope-counts").textContent,"1 needs you");
  selectValue(control(c.host,"Panel position"),"bottom");
  selectValue(control(c.host,"Cluster by"),"group");
  press(place("group:storage"));
  assert.equal(total(),"4 total");
  assert.deepEqual(rows(local()),["c","a"]);
  assert.deepEqual(rows(other()),["b","d"]);
  assert.equal(other().querySelector(".scope-name").textContent,"Other groups");
  c.render([source[0]]);
  assert.equal(total(),"1 total");
  assert.equal(local().querySelector(".scope-counts").textContent,"1 thread · 1 needs you");
  assert.equal(other(),null);
  const quiet=thread("e",{project_name:"Shared group",project_id:"storage"});
  c.render([quiet,source[1]]);
  assert.equal(total(),"1 total");
  assert.deepEqual(rows(local()),[]);
  assert.deepEqual(rows(other()),["b"]);
  assert.equal(local().querySelector(".scope-counts").textContent,"1 thread · 0 need you");
  c.render([quiet]);
  assert.equal(total(),"0 total");
  assert.equal(other(),null);
  assert.equal(c.host.querySelector(".calm").textContent,"Nothing needs you.");
  assert.deepEqual(c.opened,[]);
});

test("queue navigation restores a selected child's reading position through refresh, Escape and docking",()=>{
  const c=setup(false,(element,host)=>{
    const panel=host.querySelector(".panel");
    if(!panel||!panel.querySelector(".atlas-inspector"))return;
    const list=panel.querySelector(".requests-list");
    const height=panel.querySelector(".summary").textContent.length>100?1290:1050;
    const top=host.dataset.panel==="right"?height-panel.scrollTop:-list.scrollTop;
    const rect=(top,height)=>({top,bottom:top+height,height});
    if(element===list)return rect(top,700);
    for(const [i,row] of list.querySelectorAll(".ask-item").entries()){
      if(element===row)return rect(top+70+i*120,120);
      if(row.contains(element))return rect(top+140+i*120,32);
    }
  });
  const source=family();
  Object.assign(source[2],{needs_attention:true,attention_reason:"blocked"});
  c.render(source);enter(byAgent(c.host,"reviewer").at(-1));
  const panel=c.host.querySelector(".panel"),jump=()=>c.host.querySelector(".jump-requests");
  const first=()=>panel.querySelector(".ask-item").querySelector(".open");
  const camera=c.host.querySelector(".atlas").getAttribute("viewBox");
  assert.equal(jump().querySelector(".request-region").textContent,"1 in B · Web");
  assert.equal(jump().querySelector("b").textContent,"Requests · 2 total");
  panel.scrollTop=155;
  press(jump());
  assert.equal(panel.scrollTop,1050);
  assert.equal(c.doc.activeElement,first());
  assert.equal(jump().textContent,"Back to preview ↑");
  source[1].checkpoint.summary+=" Revised.".repeat(20);c.render(source);
  assert.equal(panel.scrollTop,1290);
  assert.equal(c.doc.activeElement,first());
  c.doc.events.keydown({key:"Escape",preventDefault(){},stopPropagation(){}});
  assert.equal(c.doc.activeElement,jump());
  assert.equal(panel.scrollTop,155);
  assert.equal(panel.querySelector(".atlas-inspector").querySelector("h2").textContent,source[1].title);
  assert.equal(c.host.querySelector(".atlas").getAttribute("viewBox"),camera);
  source[2].domain="web";c.render(source);
  assert.equal(c.doc.activeElement,jump());
  assert.equal(jump().querySelector(".request-region").textContent,"2 in A · Web");
  press(jump());assert.equal(c.doc.activeElement,first());
  press(jump());assert.equal(panel.scrollTop,155);
  press(jump());
  selectValue(control(c.host,"Panel position"),"bottom");
  assert.equal(jump(),null);
  assert.equal(panel.querySelector(".directory").scrollTop,155);
  selectValue(control(c.host,"Panel position"),"right");
  assert.equal(panel.scrollTop,155);
  press(jump());press(panel.querySelector(".locate"));
  assert.equal(c.doc.activeElement.dataset.agentId,"other");
  assert.equal(jump(),null);
  assert.equal(panel.scrollTop,0);
  assert.deepEqual(c.opened,[]);
});

test("fractional queue edges retain the focused action on reflow without undoing a deliberate scroll",()=>{
  const c=setup(true,(element,host)=>{
    const panel=host.querySelector(".panel");
    if(!panel||!panel.querySelector(".family-panel"))return;
    const rect=(top,height)=>({top,height,bottom:top+height});
    if(element===panel)return rect(20,142);
    const list=panel.querySelector(".requests-list"),row=list.querySelector(".ask-item");
    const start=21+649.90625-panel.scrollTop;
    if(element===list)return rect(start,900);
    const growth=row.querySelector("b").textContent.length>40?145.625:0;
    if(element===row)return rect(start+70,118+growth);
    if(row.contains(element))return rect(start+131.484375+growth,44);
  });
  const source=family();
  Object.assign(source[0],{needs_attention:true,attention_reason:"blocked"});
  c.render(source);enter(byAgent(c.host,"reviewer").at(-1));
  const panel=c.host.querySelector(".panel"),jump=()=>c.host.querySelector(".jump-requests");
  const open=()=>panel.querySelector(".ask-item").querySelector(".open");
  let scroll=80;
  Object.defineProperties(panel,{
    clientTop:{value:1},clientHeight:{value:140},
    scrollTop:{get:()=>scroll,set:value=>{scroll=Math.round(value);}}
  });
  press(jump());
  const key=open().dataset.atlasFocus;
  const visible=()=>{
    assert.equal(c.doc.activeElement,open());
    assert.equal(open().dataset.atlasFocus,key);
    const box=open().getBoundingClientRect();
    assert.ok(box.top>=21&&box.bottom<=161,JSON.stringify(box));
  };
  visible();
  // A previously rounded scroll can leave the bottom 0.39px beyond the frame.
  panel.scrollTop=685;
  assert.equal(open().getBoundingClientRect().bottom,161.390625);
  source[0].title="Long title ".repeat(20);c.render(source);
  visible();
  assert.equal(panel.scrollTop,832);
  const restored=panel.scrollTop;c.render(source);assert.equal(panel.scrollTop,restored);
  // Scroll the action just above the top edge and shrink the title again.
  panel.scrollTop=928;
  assert.equal(open().getBoundingClientRect().top,20.015625);
  source[0].title="Dispatch";c.render(source);
  visible();
  panel.scrollTop=620;panel.onscroll();
  assert.ok(open().getBoundingClientRect().top>161);
  source[0].title="Long title ".repeat(20);c.render(source);
  assert.equal(panel.scrollTop,620);
  assert.equal(c.doc.activeElement,open());
  assert.ok(open().getBoundingClientRect().top>161);
  press(jump());assert.equal(panel.scrollTop,80);
  assert.deepEqual(c.opened,[]);
});

test("empty selected queues return to the family and discard the shortcut on removal",()=>{
  const c=setup(true,(element,host)=>{
    if(element.classList.contains("requests-list"))return {top:850-host.querySelector(".panel").scrollTop};
  });
  const source=family();source[1]=thread("reviewer",{creation_mode:"orchestration",created_by_thread_id:"supervisor"});
  c.render(source);enter(byAgent(c.host,"reviewer").at(-1));
  const jump=()=>c.host.querySelector(".jump-requests");
  assert.equal(jump().querySelector("b").textContent,"Requests · 0 total");
  press(jump());assert.equal(c.doc.activeElement,jump());
  assert.equal(jump().textContent,"Back to preview ↑");
  press(jump());press(c.host.querySelector(".atlas-inspector").querySelector(".close"));
  press(jump());assert.equal(jump().textContent,"Back to family ↑");
  c.render([source[2]]);
  assert.equal(jump(),null);
  assert.equal(c.doc.activeElement,c.host.querySelector(".all-territories"));
  assert.deepEqual(c.opened,[]);
});

test("breadcrumb follows real ancestry across groups, selection changes and removal without opening",()=>{
  const c=setup(false),source=["root","parent","child","leaf"].map((id,i,ids)=>thread(id,{
    title:i===3?"Long title ".repeat(60):"Shared title",project_name:i?"East":"West",project_id:i?"e":"w",
    creation_mode:"orchestration",created_by_thread_id:ids[i-1]}));
  const current=()=>c.host.querySelector(".family-name");
  const ancestors=()=>c.host.querySelectorAll(".ancestor");
  c.render(source);selectValue(control(c.host,"Cluster by"),"group");
  c.ui.focusThread("leaf");
  assert.equal(current().textContent,source[3].title);
  assert.equal(current().getAttribute("aria-current"),"location");
  selectValue(control(c.host,"Family ancestors"),"child");
  assert.deepEqual(ancestors().map(e=>e.dataset.agentId),["root","parent"]);
  assert.equal(current().dataset.agentId,"child");
  press(ancestors()[0]);
  assert.equal(c.host.querySelector(".cluster.focused").dataset.domain,"group:w");
  assert.equal(current().dataset.agentId,"root");
  assert.deepEqual(ancestors(),[]);
  press(c.host.querySelectorAll(".family-member")[2]);
  assert.equal(c.host.querySelector(".cluster.focused").dataset.domain,"group:e");
  source[2].created_by_thread_id="root";source[2].title="Reassigned";
  c.render(source);
  assert.deepEqual(ancestors().map(e=>e.dataset.agentId),["root"]);
  assert.equal(current().textContent,"Reassigned");
  press(c.host.querySelector(".place"));
  assert.equal(current(),null);
  assert.equal(c.doc.activeElement,c.host.querySelector(".all-territories"));
  c.ui.focusThread("child");
  c.render(source.slice(1));
  assert.deepEqual(ancestors(),[]);
  assert.equal(current().textContent,"Reassigned");
  c.render(source.slice(1,2));
  assert.equal(current(),null);
  assert.deepEqual(c.opened,[]);
});

test("finished disclosure tracks hidden marks, previews, selected families, pins and descendants",()=>{
  const c=setup(false);
  const old=(id,parent)=>thread(id,{work_phase:"finished",updated_at:now/1000-14*86400,
    creation_mode:"orchestration",created_by_thread_id:parent});
  const source=[thread("root"),old("child","root"),old("archive"),old("ancestor"),
    thread("active",{creation_mode:"orchestration",created_by_thread_id:"ancestor"})];
  const status=()=>c.host.querySelector(".phase-disclosure")?.textContent;
  const history=()=>c.host.querySelector(".history");
  const phase=()=>c.host.querySelectorAll(".phase-entry").find(e=>e.dataset.band==="finished");
  c.render(source);press(c.host.querySelector(".index-place"));
  assert.equal(phase().querySelector("b").textContent,"3");
  assert.equal(c.host.querySelectorAll(".index-member").length,5);
  assert.equal(c.host.querySelectorAll(".folded-status").length,2);
  assert.equal(status(),"2 hidden");
  assert.equal(history().textContent,"Show 2 older finished");
  phase().focus();
  assert.equal(status(),"2 in preview");
  assert.equal(c.host.querySelector(".folded-status").textContent,"Previewed on map");
  c.render(source);
  assert.equal(c.doc.activeElement,phase());
  assert.equal(status(),"2 in preview");
  press(history());
  assert.equal(history().getAttribute("aria-expanded"),"true");
  assert.equal(status(),"2 shown");
  assert.equal(c.doc.activeElement,history());
  press(history());assert.equal(status(),"2 hidden");
  press(c.host.querySelectorAll(".index-member").find(e=>e.dataset.agentId==="child"));
  assert.equal(status(),"1 hidden");
  assert.equal(history().textContent,"Show 1 older finished");
  press(c.host.querySelector(".pin"));
  press(c.host.querySelector(".place"));
  assert.equal(status(),"1 hidden");
  press(c.host.querySelectorAll(".index-member").find(e=>e.dataset.agentId==="archive"));
  assert.equal(status(),undefined);
  assert.equal(history(),null);
  assert.deepEqual(c.opened,[]);
});

test("a visible place or member anchors the panel across request growth, sorting and removal",()=>{
  // Derive row positions from the current DOM so the same geometry applies
  // before replacement, after replacement and after each scroll adjustment.
  function measure(element,host){
    const rect=(top,height)=>({top,height,bottom:top+height});
    const panel=host.querySelector(".panel");
    if(!panel)return;
    const bottom=host.dataset.panel==="bottom";
    const requestHeight=360+panel.querySelector(".q").textContent.length;
    const list=panel.querySelector(".requests-list"),directory=panel.querySelector(".directory");
    const requestTop=-(bottom?list:panel).scrollTop;
    if(element===list)return rect(bottom?0:requestTop,requestHeight);
    if(element.classList.contains("ask-item"))return rect(requestTop+40,requestHeight-40);
    const start=bottom?0:requestTop+requestHeight;
    if(element===directory)return rect(start,700);
    let top=start+48-(bottom?directory.scrollTop:0);
    for(const row of directory.querySelectorAll(".index-member, .index-place")){
      const height=row.querySelector("b")?.textContent.length>80?1000:48;
      if(element===row)return rect(top,height);
      top+=height;
    }
  }
  for(const members of [false,true]){
    const c=setup(false,measure);
    const checkpoint={next_actor:"user",next_action:"Confirm?"};
    const threads=[thread("input",{checkpoint,attention_reason:"review",needs_attention:true}),
      thread("target",{domain:"storage",title:"Priority"}),thread("other",{domain:"storage",title:"Volume"})];
    const render=()=>c.render(threads);
    render();
    const panel=c.host.querySelector(".panel");
    if(members)press(panel.querySelector(".index-place"));
    const first=panel.querySelector(members?".index-member":".index-place");
    const key=first.dataset.atlasFocus;
    panel.scrollTop=160;first.focus();
    const top=()=>c.doc.activeElement.getBoundingClientRect().top;
    const original=top();
    const retained=expected=>{
      render();assert.equal(c.doc.activeElement.dataset.atlasFocus,key);assert.equal(top(),expected);
    };
    retained(original);assert.equal(panel.scrollTop,160);
    checkpoint.next_action+="x".repeat(850);retained(original);
    assert.equal(panel.scrollTop,1010);
    threads.push(thread("earlier",{domain:members?"storage":"Accounts",title:"Accounting"}));
    retained(original);assert.equal(panel.scrollTop,1058);
    // The user scrolled back to the requests. Leave the focused row offscreen.
    panel.scrollTop=0;checkpoint.next_action+="x".repeat(100);render();
    assert.equal(panel.scrollTop,0);assert.ok(top()>panel.clientHeight);
    assert.equal(c.doc.activeElement.dataset.atlasFocus,key);
    panel.scrollTop=1158;checkpoint.next_action="Confirm?";retained(original);
    assert.equal(panel.scrollTop,208);
    if(members){
      threads[1].title="Priority ".repeat(150);retained(0);
      panel.scrollTop+=90;retained(-90);
      threads[1].title="Priority";retained(0);
      selectValue(control(c.host,"Panel position"),"bottom");
      const directory=()=>panel.querySelector(".directory");
      directory().scrollTop=40;panel.querySelector(".requests-list").scrollTop=70;
      directory().querySelectorAll(".index-member").find(row=>row.dataset.atlasFocus===key).focus();
      threads.push(thread("insert",{domain:"storage",title:"Balance"}));
      retained(56);assert.equal(directory().scrollTop,88);
      assert.equal(panel.querySelector(".requests-list").scrollTop,70);
    }
    threads.splice(1,members?1:2);render();
    assert.equal(c.doc.activeElement,c.host.querySelector(".all-territories"));
    assert.deepEqual(c.opened,[]);
  }
});

test("territory counts include folded members and track the current inventory and requests",()=>{
  const c=setup(false),rows=family().concat(sample()[1]);
  const counts=domain=>c.host.querySelectorAll(".cluster").find(e=>e.dataset.domain===domain).querySelector(".territory-count");
  c.render(rows);
  assert.ok(byAgent(c.host,"old")[0].classList.contains("folded-finished"));
  assert.equal(counts("web").textContent,"3 threads · 1 needs you");
  assert.equal(counts("storage").textContent,"1 thread");
  assert.equal(counts("storage").querySelector(".needs-count"),null);
  assert.equal(counts("web").classList.contains("unplaced"),false);
  Object.assign(rows[0],{needs_attention:true,attention_reason:"blocked"});
  c.render(rows.slice(0,2));
  assert.equal(counts("web").textContent,"2 threads · 2 need you");
  c.render([rows[0]]);
  assert.equal(counts("web").textContent,"1 thread · 1 needs you");
  assert.equal(c.host.querySelector(".cluster-label").textContent,"A · Web");
  assert.match(c.host.querySelector(".overview-hull").getAttribute("aria-label"),/1 thread\. 1 needs you\./);
});

function catalogFamily(){
  const source=[
    thread("demo-chat",{title:"Library migration checklist",needs_attention:true,attention_reason:"blocked"}),
    thread("demo-snake",{title:"Weekend opening hours",needs_attention:true,attention_reason:"review"}),
    thread("demo-pong",{title:"Catalog import",work_phase:"implementation"}),
    thread("library-7",{title:"Newspapers and maps",work_phase:"finished",updated_at:now/1000-14*86400}),
    thread("library-8",{title:"Branch keys",work_phase:"investigation"})
  ];
  for(const [i,t] of source.entries()){
    t.domain="Catalog";
    if(i)Object.assign(t,{creation_mode:"orchestration",created_by_thread_id:i===3?"demo-pong":"demo-chat"});
  }
  return source;
}

test("overview reports the current workspace and filtered count in either grouping",()=>{
  for(const touch of [false,true]){
    const c=setup(touch),source=catalogFamily(),workspace="/projects/"+"Regional library ".repeat(12)+"catalog";
    c.render(source,workspace);
    const crumb=()=>c.host.querySelector(".crumb");
    assert.equal(crumb().querySelector(".project-name").title,workspace);
    assert.equal(crumb().querySelector("small").textContent,"5 threads");
    assert.match(crumb().querySelector(".overview-guidance").textContent,touch?/Tap.*zoom.*Drag/:/Select.*Drag.*zoom/);
    assert.equal(crumb().querySelector(".overview-scale").textContent,"Size by thread count");
    c.render(source.slice(0,1),"all");
    selectValue(control(c.host,"Cluster by"),"group");
    assert.equal(crumb().querySelector(".project-name").textContent,"All projects");
    assert.equal(crumb().querySelector("small").textContent,"1 thread");
    assert.equal(crumb().querySelector(".all-territories").textContent,"All groups");
    const svg=c.host.querySelector(".atlas"),original=svg.getAttribute("viewBox");
    press(c.host.querySelector(".index-place"));
    assert.equal(crumb().querySelector(".overview-guidance"),null);
    press(crumb().querySelector(".all-territories"));
    assert.equal(svg.getAttribute("viewBox"),original);
  }
});

test("first Fit and Reset layout use the same available height in a short overview",()=>{
  const c=setup(false);
  const create=c.doc.createElement;
  c.doc.createElement=tag=>{
    const el=create(tag);
    Object.defineProperty(el,"clientHeight",{get(){
      if (!el.classList.contains("canvas")) return 700;
      return !c.host.querySelector(".clustering") ? 295 : c.host.querySelector(".overview-guidance") ? 225 : 228;
    }});
    el.clientWidth=618;
    return el;
  };
  const source=[...catalogFamily(),...["Delivery","History","Outreach","Outreach","Outreach","Reading","Reading",null]
    .map((domain,i)=>thread("item-"+i,{domain}))];
  c.render(source);
  const svg=c.host.querySelector(".atlas"),initial=svg.getAttribute("viewBox");
  press(c.host.querySelector(".index-place"));
  press(c.host.querySelector(".reset"));
  assert.equal(svg.dataset.detail,"off");
  assert.equal(svg.getAttribute("viewBox"),initial);
});

test("short right detail fits the contour between exterior names and a full-height phase key",t=>{
  const c=setup(false),source=catalogFamily(),width=618,height=228;
  c.render(source);
  const canvas=c.host.querySelector(".canvas"),svg=c.host.querySelector(".atlas");
  Object.assign(canvas,{clientWidth:width,clientHeight:height});c.observers[0].fn();
  press(c.host.querySelector(".index-place"));
  const key=svg.querySelector(".phase-ruler"),number=(el,attr)=>Number(el.getAttribute(attr));
  assert.equal(number(key,"height"),height);
  assert.ok(number(key,"x")>0);
  assert.equal(key.querySelectorAll(".phase-entry").length,4);
  const [x,y,w]=svg.getAttribute("viewBox").split(" ").map(Number),scale=width/w;
  const points=svg.querySelector(".blob").getAttribute("d").match(/[ML][^MLZ]+/g).map(p=>{
    const [a,b]=p.slice(1).trim().split(" ").map(Number);
    return [(a-x)*scale,(b-y)*scale];
  });
  const ys=points.map(p=>p[1]),extent=Math.max(...ys)-Math.min(...ys);
  assert.ok(extent>=178);
  const translation=el=>el.getAttribute("transform").slice(10).split(")")[0].split(" ").map(Number);
  const lengths=[];
  for(const item of source.filter(row=>row.work_phase!=="finished")){
    const mark=byAgent(c.host,item.thread_id).at(-1),caption=mark.querySelector(".node-caption");
    const paper=caption.querySelector(".label-paper"),leader=caption.querySelector(".label-leader");
    assert.ok(!mark.classList.contains("label-hidden")&&leader,item.title);
    assert.equal(caption.querySelector(".node-label").textContent,item.title);
    const [mx,my]=translation(mark),[dx,dy]=translation(caption);
    const left=(mx+dx-x)*scale+number(paper,"x"),right=left+number(paper,"width");
    const top=(my+dy-y)*scale+number(paper,"y"),bottom=top+number(paper,"height");
    assert.ok(left>=0&&right<=number(key,"x")&&top>=0&&bottom<=height);
    const span=points.filter(([,v])=>v>=top-3&&v<=bottom+3);
    assert.ok(span.every(([u])=>u>right+3)||span.every(([u])=>u<left-3),item.title);
    const length=Math.hypot(number(leader,"x2")-number(leader,"x1"),number(leader,"y2")-number(leader,"y1"));
    assert.ok(length>0&&length<height/2);
    lengths.push(Math.round(length));
  }
  t.diagnostic("short map contour "+Math.round(extent)+" px, leaders "+lengths.join(", ")+" px");
  canvas.clientHeight=489;c.observers[0].fn();
  assert.equal(number(svg.querySelector(".phase-ruler"),"x"),0);
  canvas.clientHeight=height;c.observers[0].fn();
  press(c.host.querySelector(".fit"));
  assert.equal(number(svg.querySelector(".phase-ruler"),"height"),height);
  assert.equal(svg.querySelectorAll(".label-leader").length,4);
});

test("domain and family display complete names for current and revealed members",()=>{
  const c=setup(false),source=catalogFamily();
  c.render(source);
  const canvas=c.host.querySelector(".canvas"),visible=t=>{
    const mark=byAgent(c.host,t.thread_id).at(-1);
    assert.ok(!mark.classList.contains("label-hidden"),t.title);
    assert.equal(mark.querySelector(".node-label").textContent,t.title);
  };
  canvas.clientWidth=603;canvas.clientHeight=489;c.observers[0].fn();
  press(c.host.querySelector(".index-place"));
  assert.ok(byAgent(c.host,"library-7").at(-1).classList.contains("folded-finished"));
  source.filter(t=>t.thread_id!=="library-7").forEach(visible);
  canvas.clientWidth=722;canvas.clientHeight=594;c.observers[0].fn();
  enter(byAgent(c.host,"demo-chat").at(-1));
  press(c.host.querySelectorAll(".family-member").find(e=>e.dataset.agentId==="demo-snake"));
  source.forEach(visible);
  assert.equal(c.host.querySelectorAll(".lineage").length,4);
  assert.equal(c.host.querySelectorAll(".node.peeked").at(-1).dataset.agentId,"demo-snake");
});

test("detail scale separates waiting marks without moving pins or changing saved phase preferences",t=>{
  const layout=require('../plugins/agent-coord/scripts/agent_coord/web/atlas-layout.js');
  const source=catalogFamily(),field=fieldFromThreads(source,{now});
  const [parent,child]=source.map(t=>t.thread_id);
  const positions=layout.create().place("catalog",field.agents,()=>parent,field.needsUser);
  const distance=(a,b)=>Math.hypot(a.x-b.x,a.y-b.y);
  const move=(node,x,y)=>{
    node.emit("pointerdown",{button:0,clientX:0,clientY:0});
    node.emit("pointermove",{buttons:1,clientX:x,clientY:y});node.emit("pointerup");
  };
  for(const [width,height,target] of [[603,489,32],[722,589,32],[483,710,44],[618,228,32]]){
    const c=setup(target===44);c.render(source);
    const canvas=c.host.querySelector(".canvas"),svg=c.host.querySelector(".atlas");
    canvas.clientWidth=width;canvas.clientHeight=height;c.observers[0].fn();
    const saved=()=>JSON.parse([...c.data].find(([key])=>key.includes("atlas:v1:"))[1]).radial;
    const initial=saved();
    const mark=id=>byAgent(c.host,id).at(-1);
    const at=id=>{
      const [x,y]=mark(id).getAttribute("transform").slice(10,-1).split(" ").map(Number);
      return {x,y};
    };
    press(c.host.querySelector(".index-place"));
    const scale=width/Number(svg.getAttribute("viewBox").split(" ")[2]);
    const raw=distance(positions.get(parent),positions.get(child))*scale;
    const separated=distance(at(parent),at(child))*scale;
    t.diagnostic(width+"×"+height+" request centers in CSS px, world "+raw.toFixed(2)+", detail "+separated.toFixed(2));
    assert.ok(separated>=target+4);
    for(const id of [parent,child]){
      const hit=mark(id).querySelector(".node-hit");
      assert.ok(Number(hit.getAttribute("r"))*scale*2>=target-.01);
      assert.equal(hit.style.clipPath,"");
    }
    assert.equal(mark(parent).querySelector(".core").getAttribute("d"),mark(child).querySelector(".core").getAttribute("d"));
    assert.ok(Number(mark(parent).querySelector(".parent-center").getAttribute("r"))*scale>=3);
    assert.equal(mark(child).querySelector(".parent-center"),null);
    const original=at(child);
    enter(mark(child));c.render(source);
    assert.deepEqual(at(child),original);
    assert.deepEqual(saved(),initial);
    const path=svg.querySelectorAll(".lineage.active");
    assert.deepEqual(path.map(e=>[e.dataset.parent,e.dataset.child]),[[parent,child]]);
    assert.equal(svg.querySelectorAll(".lineage.related").length,3);
    assert.match(mark(child).getAttribute("aria-label"),/Needs you · /);
    const needs=svg.querySelectorAll(".phase-entry").find(e=>e.dataset.band==="needs");
    needs.focus();
    assert.deepEqual(svg.querySelectorAll(".phase-guide.phase-match").map(e=>e.dataset.band),["needs"]);
    assert.equal(svg.querySelector(".nodes").querySelectorAll(".phase-match").length,2);
    mark(child).focus();assert.equal(svg.querySelector(".phase-guide.phase-match"),null);
    // Drag inside the enlarged phase. The inverse transform must preserve
    // both pointer displacement and the engine's independent saved depth.
    move(mark(child),6,1);
    const shifted=at(child);
    assert.ok(Math.abs((shifted.x-original.x)*scale-6)<.01&&Math.abs((shifted.y-original.y)*scale-1)<.01);
    c.render(source);assert.deepEqual(at(child),shifted);
    move(mark(child),width,0);
    const pin=at(child);
    assert.ok(Math.abs((pin.x-shifted.x)*scale-width)<.01);
    assert.ok(mark(child).classList.contains("pinned"));
    const pinned=saved().pins;
    source[0].needs_attention=false;c.render(source);
    assert.deepEqual(at(child),pin);assert.deepEqual(saved().pins,pinned);
    source[0].needs_attention=true;c.render(source);
    assert.deepEqual(at(child),pin);
    press(c.host.querySelector(".pin"));
    assert.deepEqual(at(child),shifted);assert.deepEqual(saved().pins,[]);
    assert.deepEqual(c.opened,[]);
  }
});

test("Pin freely anchors the displayed point across phase changes without disturbing a manual pin",()=>{
  for(const grouping of ["domain","group"]){
    const source=catalogFamily(),c=setup(grouping==="group");
    for(const record of source)Object.assign(record,{project_name:"Library",project_id:"library"});
    c.render(source);
    if(grouping==="group")selectValue(control(c.host,"Cluster by"),grouping);
    press(c.host.querySelector(".index-place"));
    const [parent,child,working]=source.map(t=>t.thread_id),manual=source.at(-1).thread_id;
    const node=id=>byAgent(c.host,id).at(-1);
    const point=id=>node(id).getAttribute("transform").slice(10,-1).split(" ").map(Number);
    const view=()=>c.host.querySelector(".atlas").getAttribute("viewBox");
    const saved=()=>JSON.parse(c.data.get('agent-coord.atlas:v1:'+JSON.stringify(["/work",grouping]))).radial;
    const drag=(id,x,y)=>{
      const mark=node(id);
      mark.emit("pointerdown",{button:0,clientX:0,clientY:0});
      mark.emit("pointermove",{buttons:1,clientX:x,clientY:y});mark.emit("pointerup");
    };
    drag(manual,1000,0);
    const original=saved(),manualPoint=point(manual);
    assert.equal(original.pins.length,1);
    assert.ok(!original.pins[0][1].free);
    const pin=()=>press(c.host.querySelector(".pin"));
    for(const id of [parent,child,working]){
      enter(node(id));
      const before=source.map(t=>point(t.thread_id)),camera=view();
      pin();c.render(source);
      assert.equal(view(),camera);
      assert.deepEqual(source.map(t=>point(t.thread_id)),before);
      assert.equal(saved().pins.length,2);
      assert.ok(saved().pins[1][1].free);
      assert.deepEqual(saved().preferences,original.preferences);
      assert.match(c.host.querySelector(".legend").getAttribute("aria-label"),/Return to phase layout/);
      pin();
      assert.deepEqual(source.map(t=>point(t.thread_id)),before);
      assert.deepEqual(saved(),original);
    }
    enter(node(child));pin();
    const start=point(child);
    drag(child,9,5);
    const moved=point(child),scale=c.host.querySelector(".canvas").clientWidth/Number(view().split(" ")[2]);
    assert.ok(Math.abs((moved[0]-start[0])*scale-9)<.01&&Math.abs((moved[1]-start[1])*scale-5)<.01);
    const pins=saved().pins;
    Object.assign(source[1],{needs_attention:false,attention_reason:null,work_phase:"investigation"});
    c.render(source);
    assert.equal(node(child).dataset.band,"investigation");
    assert.deepEqual(point(child),moved);
    assert.deepEqual(point(manual),manualPoint);
    assert.deepEqual(saved().pins,pins);
    pin();
    assert.notDeepEqual(point(child),moved);
    assert.deepEqual(saved().pins,original.pins);
    assert.deepEqual(saved().preferences,original.preferences);
    assert.deepEqual(c.opened,[]);
  }
});

test("a selected family title keeps its full text clear of branch lines and respects Off",()=>{
  const c=setup(false),source=family().slice(0,2);
  const child=(id,parent,work_phase)=>thread(id,{work_phase,creation_mode:"orchestration",created_by_thread_id:parent});
  Object.assign(source[0],{title:"Migration plan",needs_attention:true,attention_reason:"blocked"});
  source[1].title="Weekend opening hours";
  source.push(child("import","supervisor","implementation"),child("archive","import","finished"),child("keys","supervisor","investigation"));
  c.render(source);
  const canvas=c.host.querySelector(".canvas"),svg=c.host.querySelector("svg");
  canvas.clientWidth=722;canvas.clientHeight=594;c.observers[0].fn();
  enter(byAgent(c.host,"supervisor")[0]);
  press(c.host.querySelectorAll(".family-member").find(e=>e.dataset.agentId==="reviewer"));
  const selected=byAgent(c.host,"reviewer").at(-1);
  const caption=selected.querySelector(".node-caption"),paper=caption.querySelector(".label-paper");
  assert.ok(!selected.classList.contains("label-hidden"));
  assert.equal(caption.querySelector(".node-label").textContent,source[1].title);
  const origin=e=>e.getAttribute("transform").split(")")[0].slice(10).split(" ").map(Number);
  const scale=canvas.clientWidth/Number(svg.getAttribute("viewBox").split(" ")[2]);
  const [x,y]=origin(selected).map((n,i)=>(n+origin(caption)[i])*scale);
  const left=x+Number(paper.getAttribute("x")),top=y+Number(paper.getAttribute("y"));
  const right=left+Number(paper.getAttribute("width")),bottom=top+Number(paper.getAttribute("height"));
  assert.equal(svg.querySelectorAll(".lineage").length,4);
  for(const line of svg.querySelectorAll(".lineage")){
    const [x1,y1,x2,y2]=["x1","y1","x2","y2"].map(k=>Number(line.getAttribute(k))*scale);
    const steps=Math.ceil(Math.hypot(x2-x1,y2-y1));
    for(let i=0;i<=steps;i++){
      const px=x1+(x2-x1)*i/steps,py=y1+(y2-y1)*i/steps;
      assert.ok(px<left-3||px>right+3||py<top-3||py>bottom+3);
    }
  }
  const labels=control(c.host,"Thread labels");
  selectValue(labels,"off");selected.focus();
  assert.ok(selected.classList.contains("label-hidden"));
  assert.ok(selected.getAttribute("aria-label").includes(source[1].title));
  selectValue(labels,"auto");assert.equal(caption.querySelector(".node-label").textContent,source[1].title);
});

test("zoom, phase, member and pin focus survive synchronous blur and inventory replacement",()=>{
  const c=setup(), source=family();c.render(source);
  press(c.host.querySelectorAll(".index-place")[1]);
  assert.equal(c.doc.activeElement,c.host.querySelector(".all-territories"));
  c.host.querySelector(".phase-entry").focus();c.render(source);
  assert.ok(c.doc.activeElement.classList.contains("phase-entry"));
  assert.ok(c.host.querySelector(".phase-match"));
  enter(byAgent(c.host,"reviewer").at(-1));
  c.render(source);
  assert.equal(c.doc.activeElement,byAgent(c.host,"reviewer").at(-1));
  press(c.host.querySelector(".pin"));
  assert.equal(c.doc.activeElement.textContent,"Return to phase layout");
  c.host.querySelector(".panel").scrollTop=85;
  c.render(source.map(t=>({...t,title:t.title+" revised"})));
  assert.equal(c.host.querySelector(".panel").scrollTop,85);
  assert.equal(c.doc.activeElement,c.host.querySelector(".pin"));
  assert.ok(byAgent(c.host,"reviewer").at(-1).classList.contains("pinned"));
  c.render([source[0],source[2]]);
  assert.equal(c.host.querySelector(".atlas-inspector"),null);
  assert.equal(c.host.querySelector(".family-panel"),null);
  assert.equal(c.host.querySelector(".highlight"),null);
  assert.equal(c.doc.activeElement,c.host.querySelector(".all-territories"));
  c.doc.events.keydown({key:"Escape",preventDefault(){},stopPropagation(){}});
  assert.equal(c.doc.activeElement.getAttribute("aria-label").startsWith("Web."),true);
  assert.deepEqual(c.opened,[]);
});

test("fitted territory captions and mark hit areas stay within the map and labels obey all modes",()=>{
  const c=setup(), source=family().concat(sample().slice(0,2));c.render(source);
  const canvas=c.host.querySelector(".canvas"),svg=c.host.querySelector("svg");
  canvas.clientWidth=510;canvas.clientHeight=610;c.observers[0].fn();
  const [x,y,w,h]=svg.getAttribute("viewBox").split(" ").map(Number);
  const coords=el=>el.getAttribute("transform").split(")")[0].slice(10).split(" ").map(Number);
  for(const caption of svg.querySelectorAll(".overview-caption")){
    assert.ok(!caption.classList.contains("unplaced"));
    const [cx,cy]=coords(caption),rect=caption.querySelector("rect");
    const width=Number(rect.getAttribute("width"))*w/510, height=Number(rect.getAttribute("height"))*h/610;
    assert.ok(cx-width/2>=x&&cx+width/2<=x+w&&cy>=y&&cy+height<=y+h);
  }
  for(const el of svg.querySelectorAll(".node")){
    const [cx,cy]=coords(el),r=Number(el.querySelector(".node-hit").getAttribute("r"));
    assert.ok(r*510/w>=21.99&&cx-r>=x&&cx+r<=x+w&&cy-r>=y&&cy+r<=y+h);
  }
  const labels=control(c.host,"Thread labels");
  selectValue(labels,"off");
  const visible=()=>svg.querySelectorAll(".node").filter(e=>!e.classList.contains("label-hidden"));
  assert.equal(visible().length,0);
  selectValue(labels,"needs");assert.deepEqual(visible().map(n=>n.dataset.agentId),["reviewer"]);
  selectValue(labels,"on");assert.ok(visible().length>1);
  selectValue(labels,"auto");assert.deepEqual(visible().map(n=>n.dataset.agentId),["reviewer"]);
  selectValue(control(c.host,"Panel position"),"bottom");
  assert.equal(c.host.dataset.panel,"bottom");
  assert.equal(c.doc.activeElement,control(c.host,"Panel position"));
});

test("shallow bottom maps retain full references, enlarged territories and a separate phase key",()=>{
  const names=["Branch operations","Collection care","Public programs","Reader services"];
  const source=names.flatMap((project_name,i)=>["planning","implementation","validation"].map(work_phase=>
    thread(i+"-"+work_phase,{project_name,project_id:"team-"+i,work_phase})));
  for(const [width,height,target] of [[966,132,32],[762,137,44],[870,205,32]]){
    const c=setup(target===44);c.render(source);
    const svg=c.host.querySelector("svg"),canvas=c.host.querySelector(".canvas");
    const scale=()=>width/Number(svg.getAttribute("viewBox").split(" ")[2]);
    const contourHeight=el=>{
      const points=el.getAttribute("d").match(/[ML][^MLZ]+/g).map(p=>Number(p.trim().split(" ")[1]));
      return (Math.max(...points)-Math.min(...points))*scale();
    };
    selectValue(control(c.host,"Cluster by"),"group");
    selectValue(control(c.host,"Panel position"),"bottom");
    canvas.clientWidth=width;canvas.clientHeight=height;c.observers[0].fn();
    const overview=scale();
    let right=0,baseline,previous,pitch;
    for(const [i,name] of names.entries()){
      const row=c.host.querySelectorAll(".index-place")[i];
      const place=svg.querySelectorAll(".cluster").find(e=>e.dataset.domain===row.dataset.domain);
      const caption=place.querySelector(".overview-caption"),rect=caption.querySelector("rect");
      const expected=row.querySelector(".reference").textContent+" · "+name;
      assert.equal(caption.querySelector("text").textContent,expected);
      assert.ok(!caption.classList.contains("unplaced")&&Number(rect.getAttribute("height"))>=target);
      const counts=caption.querySelector(".territory-count");
      assert.ok(!counts.classList.contains("unplaced"));
      assert.equal(counts.textContent,"3 threads");
      const y=Number(caption.getAttribute("transform").split(")")[0].split(" ")[1])*overview;
      baseline??=y;
      assert.ok(Math.abs(y-baseline)<.01);
      const center=(Number(caption.getAttribute("transform").slice(10).split(" ")[0])-Number(svg.getAttribute("viewBox").split(" ")[0]))*overview;
      if(i){
        pitch??=center-previous;
        assert.ok(Math.abs(center-previous-pitch)<1,`Uneven spacing at group ${i+1} in a ${width}px map`);
      }
      previous=center;
      const half=Number(rect.getAttribute("width"))/2;
      assert.ok(center-half>=right&&center+half<=width);
      right=center+half;
      const initial=contourHeight(place.querySelector(".overview-hit"));
      press(row);
      const detail=svg.querySelector(".detail-caption"),key=svg.querySelector(".phase-ruler");
      assert.equal(detail.querySelector("text").textContent,expected);
      assert.ok(!detail.classList.contains("unplaced"));
      if(height<200){
        assert.ok(contourHeight(svg.querySelector(".blob"))>initial*1.25);
        assert.ok(Number(key.getAttribute("x"))>0&&Number(key.getAttribute("height"))===height);
      }else assert.equal(Number(key.getAttribute("x")),0);
      assert.ok(key.querySelectorAll(".phase-entry").length>1);
      for(const hit of svg.querySelector(".nodes").querySelectorAll(".node-hit"))
        assert.ok(Number(hit.getAttribute("r"))*scale()*2>=target-.01);
      press(c.host.querySelector(".all-territories"));
      assert.equal(scale(),overview);
    }
    const hull=svg.querySelector(".overview-hull");
    hull.emit("pointerdown",{button:0,clientX:0,clientY:0});
    hull.emit("pointermove",{buttons:1,clientX:24,clientY:3});hull.emit("pointerup");
    const outline=()=>svg.querySelector(".overview-hit").getAttribute("d");
    const moved=outline();
    press(c.host.querySelector(".fit"));
    canvas.clientHeight=400;c.observers[0].fn();
    selectValue(control(c.host,"Panel position"),"right");
    assert.equal(outline(),moved);
  }
});

test("short family paths retain the selected map target and exact destinations as the dock resizes",()=>{
  for(const [width,height,target] of [[663,84,44],[762,122,44],[966,105,32]]){
    const c=setup(target===44);
    const source=["first","second","third","fourth"].map((id,i,ids)=>thread(id,{
      title:id+" subject".repeat(30),creation_mode:"orchestration",created_by_thread_id:ids[i-1],
      work_phase:i===3?"finished":"investigation",updated_at:now/1000-(i===3?14*86400:10)}));
    source.push(thread("archive",{work_phase:"finished",updated_at:now/1000-14*86400}));
    c.render(source);
    const svg=c.host.querySelector("svg"),canvas=c.host.querySelector(".canvas");
    selectValue(control(c.host,"Panel position"),"bottom");
    canvas.clientWidth=width;canvas.clientHeight=height;c.observers[0].fn();
    const inspect=id=>enter(byAgent(c.host,id).at(-1));
    const selected=id=>{
      const mark=svg.querySelector(".nodes").querySelector(".peeked");
      const [x,y,w,h]=svg.getAttribute("viewBox").split(" ").map(Number);
      const [cx,cy]=mark.getAttribute("transform").slice(10,-1).split(" ").map(Number);
      const radius=Number(mark.querySelector(".node-hit").getAttribute("r"));
      const right=x+Number(svg.querySelector(".phase-ruler").getAttribute("x"))*w/width;
      assert.equal(mark.dataset.agentId,id);
      assert.ok(cx-radius>=x&&cx+radius<=right&&cy-radius>=y&&cy+radius<=y+h);
      assert.ok(2*radius*width/w>=target-.01);
      assert.equal(c.host.querySelector(".family-name").dataset.agentId,id);
      assert.equal(c.host.querySelector(".history").getAttribute("aria-label"),"Show 1 older finished");
      assert.equal(c.host.dataset.panel,"bottom");
    };
    inspect("first");selected("first");
    for(const id of ["second","third","fourth"]){
      press(c.host.querySelectorAll(".family-member").find(e=>e.dataset.agentId===id));selected(id);
    }
    const menu=()=>control(c.host,"Family ancestors");
    menu().focus();c.render(source);assert.equal(c.doc.activeElement,menu());
    assert.deepEqual(menu().children.map(e=>e.value),["","first","second","third"]);
    selectValue(menu(),"third");selected("third");
    press(c.host.querySelector(".ancestor"));selected("first");
    press(c.host.querySelector(".place"));
    assert.equal(c.host.querySelector(".family-name"),null);
    assert.equal(c.host.querySelector(".history").textContent,"Show 2 older finished");
    assert.deepEqual(c.opened,[]);
  }
});

test("camera, territory drag and free pins are isolated by workspace and grouping",()=>{
  const c=setup(), source=family();c.render(source);
  const view=()=>c.host.querySelector("svg").getAttribute("viewBox");
  const start=view(), territory=c.host.querySelector(".overview-hull");
  const move=(element,x,y)=>{
    element.emit("pointerdown",{button:0,clientX:0,clientY:0});
    element.emit("pointermove",{buttons:1,clientX:x,clientY:y});
    element.emit("pointerup");
  };
  move(territory,60,-30);
  const shifted=c.host.querySelector(".overview-hull").querySelector("path").getAttribute("d");
  move(c.host.querySelector("svg"),-30,14);
  const panned=view();assert.notEqual(start,panned);
  c.render(source,"/another");assert.equal(view(),start);
  c.render(source);assert.equal(view(),panned);
  assert.equal(c.host.querySelector(".overview-hull").querySelector("path").getAttribute("d"),shifted);
  enter(byAgent(c.host,"reviewer")[0]);
  move(byAgent(c.host,"reviewer").at(-1),600,10);
  assert.ok(byAgent(c.host,"reviewer").at(-1).classList.contains("pinned"));
  const detail=view();
  selectValue(control(c.host,"Cluster by"),"group");
  assert.equal(c.host.querySelector(".pinned"),null);
  selectValue(control(c.host,"Cluster by"),"domain");
  assert.equal(view(),detail);assert.ok(byAgent(c.host,"reviewer").at(-1).classList.contains("pinned"));
  press(c.host.querySelector(".reset"));
  assert.equal(c.host.querySelector(".pinned"),null);assert.equal(view(),start);
  assert.deepEqual(c.opened,[]);
});

test("cross-group families move to the child's own territory and retain its literal instructions",()=>{
  const c=setup(), source=family();
  Object.assign(source[0],{project_id:"east",project_name:"East"});
  Object.assign(source[1],{project_id:"west",project_name:"West"});
  source[1].checkpoint.next_action="## Review\n- Check **approval**\n```text\nstatus_code **literal**\n```";
  c.render(source);
  selectValue(control(c.host,"Cluster by"),"group");
  enter(byAgent(c.host,"supervisor")[0]);
  press(c.host.querySelectorAll(".family-member")[1]);
  assert.equal(c.host.querySelector(".cluster.focused").dataset.domain,"group:west");
  assert.equal(c.host.querySelector(".lineage"),null,"no edge ends on an invisible parent");
  assert.equal(c.host.querySelector(".next-action").textContent,"Review\n• Check approval\nstatus_code **literal**");
  assert.equal(c.doc.activeElement,byAgent(c.host,"reviewer").at(-1));
  press(c.host.querySelector(".atlas-inspector").querySelector(".open"));
  assert.deepEqual(c.opened,["reviewer"]);
});

test("the literal Other domain and unrelated non-Latin labels stay addressable",()=>{
  const c=setup();c.render(["Other","東京","北京"].map((domain,i)=>thread("id"+i,{domain})));
  assert.equal(c.host.querySelectorAll(".index-place").length,3);
  for(const [i,row] of c.host.querySelectorAll(".index-place").entries()){
    const key=row.dataset.domain;
    press(c.host.querySelectorAll(".index-place")[i]);
    assert.equal(c.host.querySelector(".cluster.focused").dataset.domain,key);
    press(c.host.querySelector(".all-territories"));
  }
});

test("wheel zoom changes only the camera, Fit restores it, and unrelated focus stays put",()=>{
  const c=setup(), source=family();c.render(source);
  const svg=c.host.querySelector("svg"),initial=svg.getAttribute("viewBox");
  const external=c.doc.createElement("button");external.focus();
  svg.emit("wheel",{clientX:500,clientY:350,deltaY:-130});
  assert.notEqual(svg.getAttribute("viewBox"),initial);
  c.render(source);
  assert.equal(c.doc.activeElement,external);
  press(c.host.querySelector(".fit"));
  assert.equal(svg.getAttribute("viewBox"),initial);
  assert.equal(c.doc.activeElement,c.host.querySelector(".fit"));
  assert.deepEqual(c.opened,[]);
});
