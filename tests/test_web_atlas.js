"use strict";
const test = require('node:test'), assert = require('node:assert/strict');
const {fieldFromThreads, create} = require('../plugins/agent-coord/scripts/agent_coord/web/atlas.js');
const now = 1800000000000;
const thread = (id, extra = {}) => ({thread_id:id, title:'Thread '+id, project_cwd:'/work', cwd:'/work', attention:'now', status:'idle', response_state:'available', work_phase:'validation', domain:'web', created_at:now/1000-10000, updated_at:now/1000-100, ...extra});
function setup() {
  const doc = {activeElement:null, events:{}, addEventListener(type, fn) {this.events[type]=fn;}, removeEventListener(type) {delete this.events[type];}};
  class Element {
    constructor(tag) { this.tagName=tag; this.children=[]; this.attrs={}; this.dataset={}; this.style={}; this.events={}; this.isConnected=true; this.clientWidth=1000; this.clientHeight=700; this.offsetHeight=30; }
    get className() {return this.attrs.class || ''; } set className(value) {this.attrs.class=value;}
    get classList() { const read=()=>new Set(this.className.split(/\s+/).filter(Boolean)); return {
      contains:n=>read().has(n), toggle:(n,on)=>{const s=read(); if(on ?? !s.has(n))s.add(n);else s.delete(n);this.className=[...s].join(' ');},
      add:n=>{const s=read();s.add(n);this.className=[...s].join(' ');},remove:n=>{const s=read();s.delete(n);this.className=[...s].join(' ');}}; }
    append(...children) {for(const child of children){this.children.push(child);if(child instanceof Element){child.parent=this;child.isConnected=true;}}}
    replaceChildren(...children) {for(const c of this.children)if(c instanceof Element)c.isConnected=false;this.children=[];this.append(...children);}
    setAttribute(k,v) {this.attrs[k]=String(v);if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,s)=>s.toUpperCase())]=String(v);}
    getAttribute(k) {return this.attrs[k] ?? null;}
    removeAttribute(k) {delete this.attrs[k];}
    addEventListener(type,fn) {(this.events[type] ||= []).push(fn);}
    emit(type,event={}) {for(const fn of this.events[type] || [])fn({preventDefault(){},stopPropagation(){},...event});}
    matches(selector) {if(selector===':hover')return !!this.hovered;return selector.startsWith('.')?selector.slice(1).split('.').every(n=>this.classList.contains(n)):this.tagName===selector;}
    querySelectorAll(selector) {return this.children.filter(c=>c instanceof Element).flatMap(c=>[...(selector.split(',').some(s=>c.matches(s.trim()))?[c]:[]),...c.querySelectorAll(selector)]);}
    querySelector(selector) {return this.querySelectorAll(selector)[0] || null;}
    contains(item) {return this===item || this.children.some(c=>c instanceof Element && c.contains(item));}
    focus() {doc.activeElement=this;}
    remove() {this.isConnected=false;if(this.parent)this.parent.children=this.parent.children.filter(c=>c!==this);}
    getAnimations() {return [];}
    setPointerCapture() {}
  }
  doc.createElement = tag => new Element(tag); doc.createElementNS = (_,tag) => new Element(tag);
  const observers = [];
  const win = {performance:{now:()=>0},matchMedia:()=>({matches:true}),requestAnimationFrame:fn=>{fn(1000);return 1;},cancelAnimationFrame(){},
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

const request = (id, extra = {}) => thread(id, {
  needs_attention: true, attention_reason: 'review',
  checkpoint: {phase: 'validation', next_actor: 'user', next_action: 'Approve **' + id + '**?',
    summary: 'See [the report](https://example.invalid) and `results`.'}, ...extra,
});
const control = (c, key) => c.host.querySelectorAll('button,select,g,section,div').find(e => e.dataset.control === key);

test('request traversal follows queue order, retains focus, and opens only the explicit recipient', () => {
  const c = setup(), source = [request('one'), request('two'), request('three')];
  c.render(source);
  const order = c.host.querySelectorAll('.ask-item').map(e => e.dataset.agentId);
  for (const row of c.host.querySelectorAll('.ask-item')) {
    assert.equal(row.onkeydown, undefined);
    assert.equal(row.querySelectorAll('button').length, 2);
    assert.equal(row.querySelector('.q').textContent, 'Approve ' + row.dataset.agentId + '?');
  }
  for (const id of [...order, order[0]]) {
    control(c, 'Next request').onclick();
    assert.equal(c.doc.activeElement, control(c, 'Next request'));
    assert.equal(c.host.querySelector('.atlas-inspector').querySelector('h2').textContent, 'Thread ' + id);
    assert(c.host.querySelector('.atlas-inspector').children.some(e => e.textContent === 'See the report and results.'));
  }
  control(c, 'Previous request').onclick();
  assert.deepEqual(c.opened, []);
  control(c, 'open-' + order.at(-1)).onclick();
  control(c, 'queue-open-' + order[1]).onclick();
  assert.deepEqual(c.opened, [order.at(-1), order[1]]);
});

test('a removed selection cannot open a replacement after a refresh', () => {
  const c = setup(), source = [request('first'), request('second', {creation_mode:'orchestration', created_by_thread_id:'first'})];
  c.render(source);
  control(c, 'locate-second').onclick();
  assert.equal(c.doc.activeElement, control(c, 'preview'));
  assert.equal(control(c, 'member-second').getAttribute('aria-current'), 'true');
  const open = control(c, 'open-second');
  open.focus(); c.render(source.slice().reverse());
  assert.equal(c.doc.activeElement, control(c, 'open-second'));
  const interrupted = c.doc.activeElement;
  c.render(source.slice(0, 1));
  interrupted.onclick();
  assert.deepEqual(c.opened, []);
  assert.equal(c.host.querySelector('.atlas-inspector'), null);
  assert.equal(c.doc.activeElement, control(c, 'grouping'));
});

test('map redraw tolerates a blur during layer removal and returns focus after drill down', () => {
  const c = setup(); c.render(sample());
  const svg = c.host.querySelector('svg'), replace = svg.replaceChildren.bind(svg);
  const hull = c.host.querySelector('.overview-hull'), old = c.host.querySelector('.node');
  svg.replaceChildren = (...children) => { replace(...children); old.emit('blur'); };
  hull.focus(); hull.emit('keydown', {key:' '});
  assert.equal(c.doc.activeElement, control(c, 'overview'));
  c.doc.events.keydown({key:'Escape', preventDefault(){}, stopPropagation(){}});
  assert.equal(svg.dataset.detail, 'off');
  assert(c.host.contains(c.doc.activeElement));
});

test('the directory and camera preserve exact identities across workspaces and grouping', () => {
  const c = setup(), source = [request('a', {title:'Duplicate'}), request('b', {title:'Duplicate'})];
  c.render(source);
  const directory = control(c, 'directory');
  directory.value = 'b'; directory.onchange();
  const svg = c.host.querySelector('svg');
  svg.emit('keydown', {key:'+'});
  const detail = svg.getAttribute('viewBox');
  c.render(source, '/another');
  assert.equal(c.host.querySelector('.atlas-inspector'), null);
  c.render(source);
  for (const value of ['group', 'domain']) {
    const group = control(c, 'grouping'); group.value = value; group.onchange();
  }
  assert.equal(svg.getAttribute('viewBox'), detail);
  control(c, 'open-b').onclick();
  assert.deepEqual(c.opened, ['b']);
});

test('section jumps scroll only the Atlas reading pane and refresh preserves a deliberate offset', () => {
  const c = setup(), source = [request('parent'), request('child', {
    creation_mode: 'orchestration', created_by_thread_id: 'parent',
  })];
  c.render(source); c.ui.focusThread('child');
  const body = c.host.querySelector('.atlas-scroll');
  body.getBoundingClientRect = () => ({top: 150, bottom: 300});
  const sections = [['key', '.legend', 920], ['jump-requests', '.requests', 480],
    ['jump-family-panel', '.family-panel', 260], ['jump-atlas-inspector', '.atlas-inspector', 0]];
  for (const [key, selector, offset] of sections) {
    const el = body.querySelector(selector);
    el.getBoundingClientRect = () => ({top: 150 + offset - body.scrollTop});
    el.scrollIntoView = () => assert.fail('the workspace would move');
    control(c, key).onclick();
    assert.equal(body.scrollTop, offset);
    assert.equal(c.doc.activeElement, el);
  }
  body.scrollTop = 304;
  c.render(source);
  assert.equal(c.host.querySelector('.atlas-scroll').scrollTop, 304);
  assert.deepEqual(c.opened, []);
});

test('Fit retains every overview caption, full name and counts at narrow and shallow sizes', () => {
  const c = setup(), source = ['Catalog', 'Outreach', 'Reading rooms', 'Delivery', 'History', null]
    .map((domain, i) => request('subject-' + i, {domain, project_id: 'g' + (i % 4),
      project_name: ['Branch operations', 'Collections and archives', 'Public programs', 'Reader services'][i % 4]}));
  c.render(source);
  const svg = c.host.querySelector('svg');
  for (const [width, height, grouping] of [[422, 612, 'domain'], [358, 488, 'domain'], [966, 160, 'group']]) {
    svg.clientWidth = width; svg.clientHeight = height;
    const select = control(c, 'grouping'); select.value = grouping; select.onchange();
    control(c, 'fit').onclick();
    const [x, y, w, h] = svg.getAttribute('viewBox').split(' ').map(Number);
    const captions = svg.querySelectorAll('.overview-caption');
    assert.equal(captions.length, grouping === 'domain' ? 6 : 4);
    for (const caption of captions) {
      const hull = control(c, 'hull-' + caption.dataset.domain);
      assert.notEqual(caption.getAttribute('display'), 'none');
      const title = caption.querySelectorAll('.cluster-label').map(el => el.textContent).join('').replace(/\s/g, '');
      assert.equal(title, hull.getAttribute('aria-label').split('.')[0].replace(/\s/g, ''));
      assert.equal(parseInt(caption.querySelector('.cluster-sub').textContent), Number(hull.parent.dataset.threads));
      assert(caption.querySelector('.cluster-needs'));
      for (const line of caption.querySelectorAll('text')) {
        const left = Number(line.getAttribute('x')), top = Number(line.getAttribute('y'));
        assert(left > x && left < x + w && top > y && top < y + h, title);
      }
    }
  }
});

test('turning off labels preserves selection, preview and accessible name', () => {
  const c = setup(); c.render([request('parent'), request('child', {
    creation_mode: 'orchestration', created_by_thread_id: 'parent',
  })]);
  c.ui.focusThread('child');
  const labels = control(c, 'labels'); labels.value = 'off'; labels.onchange(); labels.focus();
  assert.equal(c.host.querySelector('svg').dataset.labels, 'off');
  const selected = byAgent(c.host, 'child').at(-1);
  assert(selected.classList.contains('peeked'));
  assert.match(selected.getAttribute('aria-label'), /Thread child/);
  assert.equal(c.host.querySelector('.atlas-inspector').querySelector('h2').textContent, 'Thread child');
  assert.deepEqual(c.opened, []);
});

test('side captions stay nearest their own territory and wide drags preserve world coordinates', () => {
  const c = setup(), source = Array.from({length:13}, (_,i) => thread('member-'+i, {
    project_id:'group-'+i%4,
    project_name:['Operations','Collections and archives','Public programs','Reader services'][i%4],
  }));
  c.render(source);
  const svg = c.host.querySelector('svg');
  svg.clientWidth = 966; svg.clientHeight = 156;
  const grouping = control(c,'grouping'); grouping.value = 'group'; grouping.onchange();
  const k = Number(svg.getAttribute('viewBox').split(' ')[2]) / svg.clientWidth;
  const bounds = hull => {
    const points = hull.querySelector('.overview-hit').getAttribute('d').match(/[ML][^MLZ]+/g)
      .map(value => value.slice(1).trim().split(' ').map(Number));
    const xs = points.map(p => p[0]), ys = points.map(p => p[1]);
    return {left: Math.min(...xs), right: Math.max(...xs), top: Math.min(...ys), bottom: Math.max(...ys)};
  };
  const hulls = svg.querySelectorAll('.overview-hull').map(bounds);
  svg.querySelectorAll('.overview-caption').forEach((caption,index) => {
    const lines = caption.querySelectorAll('text'), first = lines[0];
    const anchor = first.getAttribute('text-anchor');
    const width = Math.max(...lines.map(e=>e.textContent.length*(e.className==='cluster-label'?14:12)*.56*k));
    const left = Number(first.getAttribute('x')) - (anchor==='start'?0:anchor==='end'?width:width/2);
    const top = Number(first.getAttribute('y'))-12*k, right = left+width, bottom = top+lines.length*16*k;
    const distances = hulls.map(h=>Math.hypot(Math.max(0,h.left-right,left-h.right),Math.max(0,h.top-bottom,top-h.bottom))/k);
    assert.equal(distances[index], Math.min(...distances), first.textContent);
    assert(distances[index]>0 && distances[index]<20, first.textContent);
  });
  const first = svg.querySelector('.overview-hull');
  first.emit('pointerdown',{button:0, pointerId:1, clientX:10, clientY:40});
  first.emit('pointermove',{buttons:1, pointerId:1, clientX:26, clientY:40});
  assert(Math.abs((bounds(first).left-hulls[0].left)/k-16)<.01);
  first.emit('pointerup',{pointerId:1});
  const shifted = bounds(svg.querySelector('.overview-hull'));
  c.render(source);
  assert.deepEqual(bounds(svg.querySelector('.overview-hull')),shifted);
});
