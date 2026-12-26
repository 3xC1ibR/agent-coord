'use strict';
const test=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const {ThreadMentionDraft,ThreadMentions}=require('../plugins/agent-coord/scripts/agent_coord/web/thread-mentions.js');
const one={thread_id:'one',title:'Chat UI',client:'codex',attention:'now',cwd:'/project/one'};
const two={...one,thread_id:'two',attention:'archived',cwd:'/project/two'};
function draft() {const d=new ThreadMentionDraft('Ask @');d.select(4,5,one);return d;}
test('multiple same-name selections retain independent IDs across rename and UTF-16 offsets',()=>{
 const d=draft();d.edit(d.text.length,d.text.length,'and @');d.select(d.text.length-1,d.text.length,two);
 one.title='Renamed';assert.deepEqual(d.snapshot().map(r=>r.session_id),['one','two']);one.title='Chat UI';
 assert.equal(d.refs[0].text,'@Chat UI');d.edit(0,0,'😀 ');assert.equal(d.refs[0].start,7);
});
test('edits before references shift them; edits inside or removal drop bindings without retargeting duplicates',()=>{
 const d=draft();d.edit(d.text.length,d.text.length,'@');d.select(d.text.length-1,d.text.length,two);
 d.update(d.text.slice(0,4)+d.text.slice(12),{start:4,end:12});assert.deepEqual(d.refs.map(r=>r.session_id),['two']);
 const ref=d.refs[0];d.edit(ref.start+1,ref.start+2,'x');assert.equal(d.refs.length,0);
});
test('ordinary literal text and unknown programmatic replacements never create or infer references',()=>{
 const d=new ThreadMentionDraft('mail@example.com @Chat UI');assert.equal(d.snapshot().length,0);
 const selected=draft();selected.update('Ask @Chat UI renamed');assert.equal(selected.snapshot().length,0);
});
function harness() {
 const doc={activeElement:null,createElement:tag=>element(tag),addEventListener(){}};
 function element(tag){return {tag,ownerDocument:doc,attrs:{},children:[],listeners:{},hidden:true,value:'',selectionStart:0,selectionEnd:0,
 setAttribute(k,v){this.attrs[k]=v;},getAttribute(k){return this.attrs[k];},removeAttribute(k){delete this.attrs[k];},
 addEventListener(k,fn){(this.listeners[k]||=[]).push(fn);},append(...nodes){this.children.push(...nodes);},replaceChildren(...nodes){this.children=nodes;},
 focus(){doc.activeElement=this;},setSelectionRange(a,b){this.selectionStart=a;this.selectionEnd=b;}};}
 const input=element('textarea'),menu=element('div'),references=element('div');menu.id='mentions';input.focus();
 let thread='draft', loads=0;
 const mentions=new ThreadMentions({input,menu,references,getThread:()=>thread,loadThreads:async()=>{loads++;return [one,two];}});
 function edit(start,end,replacement) {input.setSelectionRange(start,end);for(const fn of input.listeners.beforeinput||[])fn({inputType:'insertText'});
 input.value=input.value.slice(0,start)+replacement+input.value.slice(end);input.setSelectionRange(start+replacement.length,start+replacement.length);
 for(const fn of input.listeners.input||[])fn({});}
 return {input,menu,references,mentions,edit,switch:id=>thread=id,loads:()=>loads};
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
test('autocomplete includes closed and duplicate names, keyboard/touch choice, Escape dismissal and email exclusion',async()=>{
 const h=harness();h.edit(0,0,'Ask @Chat');await settle();
 assert.equal(h.menu.hidden,false);assert.equal(h.menu.children.length,2);
 assert.match(h.menu.children[1].children[1].textContent,/Closed.*project\/two.*two/);
 let prevented=0;const event=key=>({key,preventDefault(){prevented++;}});
 assert.equal(h.mentions.keydown(event('ArrowDown')),true);h.mentions.keydown(event('Enter'));
 assert.equal(h.input.value,'Ask @Chat UI ');assert.equal(h.mentions.snapshot()[0].session_id,'two');assert.equal(h.references.children.length,1);
 h.edit(h.input.value.length,h.input.value.length,'and @');await settle();h.mentions.keydown(event('Escape'));
 h.mentions.render();assert.equal(h.menu.hidden,true);
 h.edit(0,h.input.value.length,'me@example.com');assert.equal(h.menu.hidden,true);assert.equal(h.mentions.snapshot().length,0);
 h.edit(0,h.input.value.length,'@Chat');await settle();h.menu.children[0].onclick();assert.equal(h.mentions.snapshot()[0].session_id,'one');
 h.references.children[0].onclick();assert.equal(h.mentions.snapshot().length,0);assert.equal(h.input.value,' ');
 assert.ok(prevented>=3);
});
test('draft switches, pane restore, send failure and edits during send keep exact associations',async()=>{
 const h=harness();h.edit(0,0,'@Chat');await settle();h.mentions.choose(one);
 const text=h.input.value,refs=h.mentions.snapshot();
 h.switch('other');h.input.value='plain';h.mentions.render();assert.equal(h.mentions.snapshot().length,0);
 h.switch('draft');h.input.value=text;h.mentions.render();assert.deepEqual(h.mentions.snapshot(),refs);
 h.mentions.restore('draft',text,refs);assert.deepEqual(h.mentions.snapshot(),refs);
 h.edit(text.length,text.length,'new instruction');h.mentions.sent('draft',text,refs);assert.deepEqual(h.mentions.snapshot(),refs);
 h.mentions.sent('draft',h.input.value,refs);h.input.value='';h.mentions.render();assert.equal(h.mentions.snapshot().length,0);
});
const source=fs.readFileSync(require.resolve('../plugins/agent-coord/scripts/agent_coord/web/app.js'),'utf8');
test('normal send and queue include selected references and failed submission retains them',async()=>{
 for(const mode of ['steer','queue']) {
  const d=draft(),input={value:d.text};const calls=[];
  const state={selected:'receiver',detail:{work_thread:{browser_session:true,client:'codex',attention:'now'},running:false},
    mentions:{snapshot:()=>d.snapshot(),sent:()=>{d.refs=[];}},drafts:new Map(),commandFeedback:new Map()};
  const ctx=vm.createContext({state,$:()=>input,sessionPath:id=>'sessions/'+id,isSessionDraft:()=>false,
    renderStatus(){},refreshDetail:async()=>{},refreshList:async()=>{},api:async(path,body)=>{calls.push({path,body});return{};}});
  ctx.DispatchUI=require('../plugins/agent-coord/scripts/agent_coord/web/dispatch.js');
  const storage=new Map();ctx.sessionStorage={getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)};
  vm.runInContext(source.slice(source.indexOf('async function sendMessage('),source.indexOf('$("composer").onsubmit')),ctx);
  const refs=d.snapshot();await ctx.sendMessage(mode);assert.deepEqual(calls[0].body.mentions,refs);
  assert.equal(calls[0].path,mode==='queue'?'sessions/receiver/queue':'sessions/receiver/messages');
  input.value='@Chat UI';d.text=input.value;d.refs=[{start:0,end:8,text:input.value,session_id:'one'}];
  ctx.api=async()=>{throw Error('Send failed');};await assert.rejects(ctx.sendMessage(),/Send failed/);assert.equal(d.refs.length,1);
 }
});
test('appending letters to a selected name clears its identity while punctuation and surrounding instructions preserve it',()=>{
 const d=draft();d.edit(d.refs[0].end,d.refs[0].end,'Changed');assert.equal(d.refs.length,0);
 const safe=draft();safe.edit(safe.refs[0].end,safe.refs[0].end,', please');assert.equal(safe.refs.length,1);
});
test('actual conversation navigation restores textarea before rendering mention state',async()=>{
 const h=harness();h.switch('first');h.mentions.restore('first','first text');h.input.value='first text';
 const d=draft();h.mentions.restore('second',d.text,d.snapshot());
 const controls=new Map([['message',h.input]]);
 const $=id=>{if(!controls.has(id))controls.set(id,{value:'',dataset:{},classList:{remove(){},add(){}},replaceChildren(){}});return controls.get(id);};
 const state={selected:'first',detail:{},drafts:new Map([['second',d.text]]),closing:new Set(),conversations:new Map()};
 const ctx=vm.createContext({state,$,savedViews:null,navigation:null,notifications:null,history:{replaceState(){}},
  retainConversation(){},setNavigation(){},conversationEntry:()=>({detail:null}),
  renderStatus(){h.switch(state.selected);h.mentions.render();},renderTitle(){},renderList(){},node:()=>({}),refreshDetail:async()=>false});
 vm.runInContext(source.slice(source.indexOf('async function select('),source.indexOf('async function refreshDetail(')),ctx);
 await ctx.select('second');assert.deepEqual(h.mentions.snapshot('second',d.text),d.snapshot());
});
test('chat history displays readable references while literal or malformed mapping text stays intact',()=>{
 const {displayMessage}=require('../plugins/agent-coord/scripts/agent_coord/web/thread-mentions.js');
 const d=draft(),marker='\n\n[Selected thread references; positions are UTF-16 offsets in the user text above]\n';
 assert.deepEqual(displayMessage(d.text+marker+JSON.stringify(d.refs)),{text:d.text,refs:d.refs});
 for(const suffix of ['ordinary text','[]',JSON.stringify([{...d.refs[0],text:'@Different'}])]) {
  const text=d.text+marker+suffix;assert.deepEqual(displayMessage(text),{text,refs:[]});
 }
});
test('schedule editor restores selected identities and sends its edited snapshot through the existing schedule path',async()=>{
 const h=harness(),doc=h.input.ownerDocument,controls=new Map(),calls=[];
 doc.getElementById=id=>{if(!controls.has(id)){
  const el=doc.createElement('input');el.id=id;el.open=false;
  el.showModal=()=>el.open=true;el.close=()=>el.open=false;
  Object.defineProperty(el,'options',{get:()=>el.children.flatMap(n=>n.tag==='optgroup'?n.children:[n])});
  controls.set(id,el);
 }return controls.get(id);};
 const module={exports:{}};
 const ctx=vm.createContext({module,ThreadMentions,crypto:require('node:crypto').webcrypto,Date,Intl,setInterval,clearInterval});
 vm.runInContext(fs.readFileSync(require.resolve('../plugins/agent-coord/scripts/agent_coord/web/schedules.js'),'utf8'),ctx);
 const d=draft();
 const ui=new module.exports.ScheduledPromptsUI({document:doc,getDraft:()=>({message:d.text,mentions:d.refs,settings:{cwd:'/repo',model:'available-model',client:'codex'}}),onError(){},
  api:async(path,body)=>{calls.push({path,body});return {data:path.startsWith('models?')?[{model:'available-model',supportedReasoningEfforts:[{reasoningEffort:'medium'}]}]:[]};}});
 ui.showList=async()=>{};await ui.open();assert.deepEqual(ui.mentions.snapshot(),d.refs);
 await ui.save();const post=calls.find(c=>c.path==='schedules');assert.deepEqual(post.body.mentions,d.refs);
 const item={id:'saved',version:1,message:d.text,mentions:d.refs,settings:{cwd:'/repo',model:'available-model'},run_at:Date.now()/1000+86400};
 await ui.open(item);doc.getElementById('schedule-message').value='Edited literal @Chat UI';await ui.save();
 assert.equal(calls.find(c=>c.path==='schedules/saved').body.mentions,undefined);
});
test('first message in a new conversation carries resolved mentions and clears the submitted draft',async()=>{
 const h=harness(),d=draft(),calls=[];h.switch('new-session');h.input.value=d.text;h.mentions.restore('new-session',d.text,d.refs);
 const state={selected:'new-session',newSessionDraft:{session:{client:'codex'}},drafts:new Map(),commandFeedback:new Map(),mentions:h.mentions};
 const ctx=vm.createContext({state,$:()=>h.input,sessionPath:id=>'sessions/'+id,isSessionDraft:()=>state.selected==='new-session',
  api:async(path,body)=>{calls.push({path,body});return path==='sessions'?{session:{thread_id:'created'}}:{};},
  select:async id=>{state.selected=id;h.switch(id);h.input.value=state.drafts.get(id)||'';},refreshList:async()=>{},showError(){}});
 vm.runInContext(source.slice(source.indexOf('function conversationEntry('),source.indexOf('function retainConversation(')),ctx);
 vm.runInContext(source.slice(source.indexOf('async function sendSessionDraft('),source.indexOf('$("new-session").onclick',source.indexOf('async function sendSessionDraft('))),ctx);
 ctx.DispatchUI=require('../plugins/agent-coord/scripts/agent_coord/web/dispatch.js');
 const storage=new Map();ctx.sessionStorage={getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)};
 await ctx.sendSessionDraft(d.text,[],d.refs);
 assert.deepEqual(calls[1].body.mentions,d.refs);assert.equal(calls[1].path,'sessions/created/messages');
 assert.equal(h.mentions.snapshot('created','').length,0);assert.equal(state.newSessionDraft,null);
});
test('files and threads share autocomplete but keep explicit identities through draft restore and history',async()=>{
 const h=harness();let resolveOld;
 h.mentions.getWorkspace=()=>'/project';
 h.mentions.loadFiles=async query=>query==='stale'?new Promise(resolve=>resolveOld=resolve):[{kind:'file',root:'/project',path:'docs/Chat UI.md'}];
 h.edit(0,0,'Ask @Chat');await settle();await new Promise(r=>setTimeout(r,140));await settle();
 assert.equal(h.mentions.matches.length,3);
 assert.match(h.menu.children[2].children[1].textContent,/File.*project/);
 h.menu.children[2].onclick();
 const refs=h.mentions.snapshot();assert.equal(refs[0].kind,'file');assert.equal(refs[0].path,'docs/Chat UI.md');assert.equal(refs[0].session_id,undefined);
 const restored=new ThreadMentionDraft(h.input.value,refs);assert.deepEqual(restored.snapshot(),refs);
 const marker='\n\n[Selected workspace and thread references; positions are UTF-16 offsets in the user text above]\n';
 assert.deepEqual(ThreadMentions.displayMessage(h.input.value+marker+JSON.stringify(refs)),{text:h.input.value,refs});
 h.edit(refs[0].start+2,refs[0].start+3,'x');assert.equal(h.mentions.snapshot().length,0);
 h.edit(0,h.input.value.length,'@stale');await new Promise(r=>setTimeout(r,140));await settle();
 h.edit(0,h.input.value.length,'@Chat');await new Promise(r=>setTimeout(r,140));await settle();
 resolveOld([{kind:'file',root:'/project',path:'stale.txt'}]);await settle();assert.equal(h.mentions.matches.some(t=>t.path==='stale.txt'),false);
});

test('extending a selected filename invalidates the original file binding',()=>{
 const d=new ThreadMentionDraft('@');d.select(0,1,{kind:'file',path:'app.js',root:'/project'});
 const ref=d.refs[0];d.edit(ref.end,ref.end,'.bak');assert.equal(d.snapshot().length,0);
});

test('reference removal survives blur rendering and preserves other bindings and drafts',async()=>{
 const h=harness();
 h.edit(0,0,'📊 @');await settle();h.mentions.choose(one);
 h.edit(h.input.value.length,h.input.value.length,'and @');h.mentions.choose(two);
 h.mentions.restore('other','untouched');
 const first=h.references.children[0];
 h.input.ownerDocument.activeElement=first;
 h.mentions.render();
 assert.equal(h.references.children[0],first);
 assert.match(first.getAttribute('aria-label'),/Remove reference @Chat UI one/);
 first.onclick();
 assert.equal(h.input.value,'📊  and @Chat UI ');
 assert.deepEqual(h.mentions.snapshot(),[{start:8,end:16,text:'@Chat UI',session_id:'two'}]);
 assert.equal(h.input.ownerDocument.activeElement,h.input);
 assert.equal(h.mentions.draft('other').text,'untouched');
 const stale=h.references.children[0];
 h.switch('other');h.input.value='untouched';stale.onclick();
 assert.equal(h.input.value,'untouched');
});

for(const key of ['Enter','Tab'])test(key+' reveals a hidden choice and ignores repeats through completion',async()=>{
 const h=harness();h.edit(0,0,'@');await settle();
 const press=(key,repeat=false)=>h.mentions.keydown({key,repeat,preventDefault(){}});
 Object.assign(h.menu,{clientHeight:48,clientTop:0,scrollTop:0,getBoundingClientRect:()=>({top:0})});
 h.menu.children.forEach((row,index)=>row.getBoundingClientRect=()=>({top:index*48-h.menu.scrollTop,height:48}));
 press('ArrowUp');assert.equal(h.menu.scrollTop,48);
 assert.equal(h.input.getAttribute('aria-activedescendant'),'mentions-1');
 h.menu.scrollTop=0;assert.ok(press(key));assert.equal(h.menu.scrollTop,48);
 assert.ok(press(key,true));assert.equal(h.input.value,'@');
 assert.ok(press(key));assert.ok(press(key,true));
 assert.equal(h.mentions.snapshot()[0].session_id,'two');
 assert.equal(press(key),false);
});

test('refresh tracks identities and never substitutes a delayed file for a dropped thread',async()=>{
 const h=harness();
 h.mentions.catalog=Array.from({length:8},(_,index)=>({...one,thread_id:String(index)}));
 h.edit(0,0,'@');
 const press=key=>h.mentions.keydown({key,preventDefault(){}});
 press('ArrowUp');
 h.mentions.catalog.reverse();h.mentions.render();
 assert.equal(h.mentions.index,0);
 h.mentions.catalog.reverse();h.mentions.render();
 assert.equal(h.mentions.index,7);
 h.mentions.files=[{kind:'file',path:'file',root:'/project'}];h.mentions.render();
 press('Enter');assert.equal(h.input.value,'@');assert.deepEqual(h.mentions.snapshot(),[]);
 press('ArrowUp');press('Enter');assert.equal(h.mentions.snapshot()[0].path,'file');
});

test('composition, cancellation and blur suppress delayed results',async()=>{
 const h=harness();
 let resolve;
 h.mentions.loadThreads=()=>new Promise(done=>resolve=done);
 h.edit(0,0,'@');await settle();
 assert.ok(h.mentions.keydown({key:'Escape',preventDefault(){}}));
 resolve([one]);await settle();assert.ok(h.menu.hidden);
 h.edit(1,1,'C');assert.equal(h.menu.hidden,false);
 h.input.listeners.compositionstart[0]();
 assert.equal(h.mentions.keydown({key:'Enter',isComposing:true}),false);
 assert.ok(h.menu.hidden);
 h.input.listeners.compositionend[0]();
 h.input.ownerDocument.activeElement=null;h.input.listeners.blur[0]();
 h.mentions.files=[{kind:'file',path:'Chat',root:'/project'}];h.mentions.render();
 assert.ok(h.menu.hidden);assert.equal(h.input.value,'@C');
 assert.equal(h.input.getAttribute('aria-activedescendant'),undefined);
});

test('conversation options distinguish identical thread metadata and colliding ID suffixes',async()=>{
 const h=harness();
 h.mentions.conversation=true;
 h.input.ownerDocument.createElementNS=(_,tag)=>h.input.ownerDocument.createElement(tag);
 const ids=['first-abcdef12','second-abcdef12','third-01234567'];
 h.mentions.catalog=ids.map(thread_id=>({...one,thread_id}));
 h.edit(0,0,'@Chat');
 const labels=h.menu.children.map(option=>option.getAttribute('aria-label'));
 ids.forEach((id,index)=>assert.ok(labels[index].endsWith(id)));
 assert.deepEqual(h.menu.children.map(option=>option.children.at(-1).textContent),
   [ids[0],ids[1],'01234567']);
 h.menu.children[1].onclick();
 assert.equal(h.mentions.snapshot()[0].session_id,ids[1]);
});

test('conversation file options show the exact workspace and preserve relative paths',()=>{
 const h=harness();
 h.mentions.conversation=true;
 const doc=h.input.ownerDocument;
 doc.createElementNS=(_,tag)=>doc.createElement(tag);
 const text=node=>typeof node==='string'?node:node.textContent+node.children.map(text).join('');
 h.mentions.catalog=[];
 h.mentions.files=[
   {kind:'file',root:'/work/project',path:'report.csv'},
   {kind:'file',root:'/work/project',path:'north/report.csv'},
   {kind:'file',root:'/archive/',path:'north/report.csv'},
   {kind:'file',root:'/',path:'south/report.csv'},
 ];
 h.edit(0,0,'@report');
 const locations=h.menu.children.map((option,index)=>{
   const file=h.mentions.files[index];
   assert.equal(option.getAttribute('aria-label'),'File '+file.path+' · '+file.root);
   const detail=option.children.find(child=>child.className==='mention-detail');
   return text(detail);
 });
 assert.deepEqual(locations,['/work/project','/work/project/north/','/archive/north/','/south/']);
 h.menu.children[2].onclick();
 const [ref]=h.mentions.snapshot();
 assert.equal(ref.root,'/archive/');
 assert.equal(ref.path,'north/report.csv');
});

test('file emphasis covers the shortest distinguishing directory suffix across visible results',()=>{
 const {mentions}=harness();
 const file=(root,path)=>({kind:'file',root,path});
 const suffixes=(...files)=>{
   mentions.matches=[one,...files];
   return files.map(item=>{
     const {name,root,directory,offset}=mentions.fileLocation(item);
     assert.equal(directory+name,item.path);
     return (root+directory).slice(offset);
   });
 };
 const north=file('/work','reports/north/annual/summary.csv');
 const south=file('/work','reports/south/annual/summary.csv');
 const other=file('/work','reports/archive/summary.csv');
 assert.deepEqual(suffixes(north,south,other),['north/annual/','south/annual/','archive/']);
 assert.deepEqual(suffixes(north,file('/work','reports/south/annual/summary.txt')),['','']);
 assert.deepEqual(suffixes(north),['']);
 assert.deepEqual(suffixes(file('/a/shared','data/report'),file('/b/shared/','data/report')),
   ['a/shared/data/','b/shared/data/']);
 assert.deepEqual(suffixes(file('/project/a','report'),file('/project/b','report')),['a','b']);
 assert.deepEqual(suffixes(file('/','report'),file('/project','report')),['/','project']);
});
