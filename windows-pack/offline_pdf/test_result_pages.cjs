// Exercise the task preview with real in-memory ZIPs and a deterministic
// renderer. Each returned thumbnail identifies the file and the page drawn.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
function section(first,last){
  const start=html.indexOf(first),end=html.indexOf(last,start);
  assert.ok(start>=0&&end>start,first);
  return html.slice(start,end);
}
function mount(beforeRead){
  const document={};
  const el=(tag,cls,textContent)=>({
    tag,cls,textContent,style:{},children:[],
    append(...xs){this.children.push(...xs)},
    replaceChildren(...xs){this.children=xs},
    add(x){this.append(x)},showModal(){this.open=true},
    close(){this.open=false;this.onclose?.()},
    focus(){document.activeElement=this},
    setAttribute(name,value){this[name]=value},
    querySelector(tag){return this.children.find(n=>n.tag===tag)}
  });
  document.body=el("body");
  const queue=el("dialog"),results=el("div"),tools=el("div");
  queue.id="queue";queue.open=true;results.id="jobs";queue.append(tools,results);
  document.body.append(queue);
  function $(id,node=document.body){
    if(node.id===id)return node;
    for(const child of node.children||[]){
      const hit=$(id,child);if(hit)return hit;
    }
  }
  const source=new File(["5"],"original.pdf"),reads=[];
  async function request(action,[input],{offset,detail}){
    if(action==="word-pdf"){reads.push(action);return {blob:async()=>input}}
    assert.equal(action,"preview");
    if(beforeRead)await beforeRead(detail);
    const total=Number(await input.text());
    assert.ok(offset>=0&&offset<total,"Page must exist");
    const image=input.name+"#"+(offset+1);
    reads.push(image);
    return {json:async()=>({offset,total,thumbnails:[image]})};
  }
  const api=new Function("el","request","document","Option","$","reviewTools",[
    '"use strict";const t=(cn,en)=>en,finishGroup=()=>{},jpeg=x=>x,mimeExt=n=>n.slice(n.lastIndexOf("."));',
    'const jobs=[],reviewFilter={mode:"all",offset:0};let packing=false;',
    'const drawTasks=()=>{$("jobs").replaceChildren();drawReview()};',
    section("function reviewChanged(","function reviewWarning("),
    section("const reviewKinds=","const reviewCodes="),
    section("const notePage=","function restoredNotes("),
    section("function selectReviews(","// The submit bar controls"),
    section("function command(","function remember("),
    section("function parseRange(","function syncSelection("),
    section("function splitOutputs(","const partColor="),
    section("const zipEncoder=","const canSnapshot="),
    section("async function storedEntries(","async function collectEntries("),
    section("async function zipResults(","async function exportJobs("),
    section("const taskPreview=","async function comparePDF("),
    section("async function previewJob(","function sendable("),
    section("function tileSourcePages(","function finishGroup("),
    "return {finishJob,previewJob,previewBox,previewNav,zipResults,resetTaskImage,taskPreview,drawTasks,jobs,reviewFilter,reviewIndex,reviewChanged,snapshotReview}"
  ].join("\n"))(el,request,document,function(text,value){return {text,value}},$,tools);
  async function job(action,params,sizes,ext="pdf"){
    const parts=sizes.map((n,i)=>({name:"part"+(i+1)+"."+ext,file:new Blob([String(n)])}));
    const file=parts.length===1?new File([parts[0].file],parts[0].name):
      new File([await api.zipResults(parts,()=>{})],"outputs.zip");
    const j={action,params,result:{file},items:[source]};
    api.finishJob(j);
    assert.deepEqual(j.params,{});
    assert.deepEqual(j.items,[]);
    return j;
  }
  const picker=()=>api.previewNav.querySelector("select");
  const pageBar=()=>api.previewNav.children.find(n=>n.tag==="div"&&!n.id);
  async function choose(part){
    picker().value=part-1;
    await picker().onchange();
  }
  function check(part,output,original){
    if(picker())assert.equal(+picker().value,part-1);
    const grid=api.previewBox.children[0];
    if(output)assert.equal(+pageBar().querySelector("input").value,output);
    if(original){
      const [left,right]=grid.children;
      assert.equal(+left.querySelector("figcaption").querySelector("input").value,original);
      assert.equal(left.querySelector("img").src,"original.pdf#"+original);
      if(output)assert.equal(right.querySelector("img").src,"part"+part+".pdf#"+output);
    }else assert.equal(grid.src,"part"+part+".pdf#"+output);
  }
  function click(id){
    const button=$(id);assert.ok(button&&!button.disabled&&!button.hidden,id);
    return button.onclick();
  }
  function filter(id,value){
    const select=$(id);select.value=value;select.onchange();
  }
  function addReview(j,rows){
    Object.assign(j,{n:api.jobs.length+1,source:source.name,review:rows});
    api.jobs.push(j);api.drawTasks();
    return j;
  }
  return {...api,job,choose,check,reads,next:()=>pageBar().children.find(n=>n.id==="taskNext").onclick(),
    $,click,filter,addReview,document};
}

test("custom split groups use local offsets for previews, global offsets for layer checks and source pages for notes",async()=>{
  const api=mount(),j=await api.job("split",{groups:"4-5,1-4"},[2,4]);
  await api.previewJob(j);api.check(1,1,4);
  await api.next();api.check(1,2,5);
  await api.choose(2);api.check(2,1,1);
  await api.next();api.check(2,2,2);
  await api.previewJob(j,6,"Layers",true);api.check(2,4,4);
  await api.choose(1);api.check(1,1,4);
  await api.next();api.check(1,2,5);
  await api.previewJob(j,3,"Source note");api.check(2,3,3);
});
test("fixed split supports a short final part, single output and restored sessions without input copies",async()=>{
  const api=mount(),j=await api.job("split",{every:2},[2,2,1]);
  await api.previewJob(j);await api.choose(3);api.check(3,1,5);
  const before=api.reads.length;
  await api.previewJob({action:j.action,result:j.result},5,"Layers",true);
  api.check(3,1);
  assert.ok(api.reads.slice(before).every(name=>!name.startsWith("original")));
  const one=await api.job("split",{groups:"5、2"},[2]);
  await api.previewJob(one);api.check(1,1,5);
  await api.next();api.check(1,2,2);
});
test("manual part change takes priority over a slow review lookup after session restore",async()=>{
  const started=Promise.withResolvers(),resume=Promise.withResolvers();
  const api=mount(detail=>{if(!detail){started.resolve();return resume.promise}});
  const j=await api.job("split",{every:2},[2,2,1]);
  const opening=api.previewJob({action:j.action,result:j.result},5,"Layers",true);
  await started.promise;
  await api.choose(2);api.check(2,1);
  resume.resolve();await opening;
  api.check(2,1);
});
test("one-file-per-page PDFs and images follow the order of selection across ZIP entries",async()=>{
  for(const [action,ext] of [["extract","pdf"],["pdf-image","png"]]){
    const api=mount(),j=await api.job(action,{pages:"4,1,3",separate:true},[1,1,1],ext);
    const output=ext==="pdf"?1:null;
    await api.previewJob(j);api.check(1,output,4);
    await api.choose(3);api.check(3,output,3);
    await api.previewJob(j,2,"Output",true);api.check(2,output,1);
    await api.choose(1);api.check(1,output,4);
    const all=await api.job(action,{pages:"",separate:true},[1,1,1,1,1],ext);
    await api.previewJob(all);await api.choose(5);api.check(5,output,5);
    api.resetTaskImage();
  }
});
test("tile mapping keeps original order around unselected pages and respects per-page cuts",async()=>{
  const api=mount(),params={pages:"4,2",rows:1,cols:2,keepOthers:true,
    pageEdits:{4:{cutsX:[.2,.7],cutsY:[]}}};
  const kept=await api.job("tile",params,[8]);
  assert.deepEqual(kept.pageMap.slice(0,8),[1,2,2,3,4,4,4,5]);
  await api.previewJob(kept,3,"Layer",true);api.check(1,3,2);
  await api.next();api.check(1,4,3);
  await api.previewJob(kept,4,"Source note");api.check(1,5,4);
  const selected=await api.job("tile",{...params,keepOthers:false},[5]);
  assert.deepEqual(selected.pageMap,[4,4,4,2,2]);
  await api.previewJob(selected,4,"Layers",true);api.check(1,4,2);
  const all=await api.job("tile",{cutsX:[],cutsY:[.2,.6],rows:2,cols:2},[15]);
  await api.previewJob(all,7,"Layers",true);api.check(1,7,3);
  const protectedJob=await api.job("tile",{...params,password:"test"},[8]);
  assert.equal(protectedJob.reference,undefined);
  assert.equal(protectedJob.pageMap,undefined);
});
test("review controls follow the selected task and category, save the same checks and return focus on completion",async()=>{
  const api=mount(),{$,click,filter}=api;
  const first=api.addReview(await api.job("stamp",{},[5]),[[11,4,3],[10,2,1],[11,1,2]]);
  const other=api.addReview(await api.job("stamp",{},[5]),[[11,1,6]]);
  click("pendingReview");filter("reviewTask","1");filter("reviewKind","11");
  await click("locate-1-11-1");
  assert.equal($("reviewPosition").textContent,"#1 · Pending 1 / 2");
  assert.equal(api.document.activeElement,$("reviewPosition"));
  assert.ok($("reviewPrev").disabled);
  await click("reviewNext");api.check(1,4,4);
  assert.ok($("reviewNext").disabled);
  await click("reviewPrev");api.check(1,1,1);
  await click("reviewAdvance");api.check(1,4,4);
  assert.equal($("reviewPosition").textContent,"#1 · Pending 1 / 1");
  assert.equal(api.document.activeElement,$("reviewAdvance"));
  await click("reviewAdvance");
  assert.equal(api.taskPreview.open,false);
  assert.equal(api.document.activeElement,$("pendingReview"));
  assert.equal($("exportReview").disabled,true);
  assert.equal(other.checkedPages,undefined);
  assert.ok(api.reviewChanged(first));
  assert.deepEqual(api.snapshotReview(first),[[11,4,3,true],[10,2,1],[11,1,2,true]]);
  click("reviewedTasks");await click("locate-1-11-4");
  assert.equal($("reviewAdvance").textContent,"Undo check");
  await click("reviewAdvance");api.check(1,1,1);
  await click("reviewAdvance");
  assert.equal(api.document.activeElement,$("reviewedTasks"));
  assert.equal(api.reviewChanged(first),false);
  await api.previewJob(first);assert.equal($("reviewSteps"),undefined);
});
test("review navigation crosses page groups, retains the source filter and closes on the current row",async()=>{
  const api=mount(),{$,click}=api;
  const j=await api.job("stamp",{},[30]);
  delete j.reference;
  api.addReview(j,Array.from({length:26},(_,i)=>[11,26-i,1]));
  click("pendingReview");await click("locate-1-11-24");
  await click("reviewNext");
  assert.equal(api.reviewFilter.offset,24);
  assert.equal($("reviewPosition").textContent,"#1 · Pending 25 / 26");
  click("closeTaskPreview");
  assert.equal(api.document.activeElement,$("locate-1-11-25"));
  await click("locate-1-11-25");
  await click("reviewAdvance");
  await click("reviewAdvance");
  assert.equal(api.reviewFilter.offset,0);
  assert.equal($("reviewPosition").textContent,"#1 · Pending 24 / 24");
});
test("failed or slow review previews cannot check an unseen item or replace a newer image",async()=>{
  const slow=Promise.withResolvers();
  let mode="slow";
  const api=mount(()=>{
    if(mode==="slow")return slow.promise;
    if(mode==="error")throw new Error("Preview unavailable");
  });
  const {$,click}=api;
  const first=api.addReview(await api.job("stamp",{},[5]),[[11,1,1]]);
  api.addReview(await api.job("stamp",{},[5]),[[11,2,1]]);
  click("pendingReview");
  const pending=click("locate-1-11-1");
  assert.ok($("reviewAdvance").disabled);
  const stale=$("reviewAdvance").onclick;
  mode="error";await click("reviewNext");
  assert.ok($("reviewAdvance").disabled);
  assert.equal($("reviewRetry").hidden,false);
  mode="success";await click("reviewRetry");
  api.check(1,2,2);assert.equal($("reviewAdvance").disabled,false);
  slow.resolve();await pending;stale();
  assert.equal(first.checkedPages,undefined);
  assert.equal($("reviewPosition").textContent,"#2 · Pending 2 / 2");
  api.check(1,2,2);
});
test("the review dialog reuses a local Office rendering only while that result stays open",async()=>{
  const api=mount(),j=await api.job("pdf-word",{},[5],"docx");
  api.addReview(j,[[11,1,1],[11,2,1]]);
  api.click("pendingReview");await api.click("locate-1-11-1");
  await api.click("reviewNext");
  assert.equal(api.reads.filter(x=>x==="word-pdf").length,1);
  api.click("closeTaskPreview");await api.click("locate-1-11-2");
  assert.equal(api.reads.filter(x=>x==="word-pdf").length,2);
});
test("all tasks counts checks without sorting thousands of rows and invalidates replaced review data",async()=>{
  const api=mount(),{$}=api;
  const j=api.addReview(await api.job("stamp",{},[5]),Array.from({length:1000},(_,i)=>[11,1000-i,1]));
  const cached=api.reviewIndex(j);
  assert.equal(cached.sorted,false);
  j.checkedPages=new Set(["11-2"]);api.drawTasks();
  assert.equal($("pendingReview").textContent,"Pending review · 999");
  assert.equal(api.reviewIndex(j),cached);assert.equal(cached.sorted,false);
  j.review=[[10,1,1],[10,2,1]];api.drawTasks();
  assert.equal($("pendingReview").textContent,"Pending review · 2");
  assert.notEqual(api.reviewIndex(j),cached);
  api.click("pendingReview");assert.equal(api.reviewIndex(j).sorted,true);
});
