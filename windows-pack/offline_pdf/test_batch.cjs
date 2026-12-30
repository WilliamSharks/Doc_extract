// Run from the project root with node --test windows-pack/offline_pdf/test_batch.cjs.
// Drive the actual inline queue with disposable File objects, never external endpoints.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync,existsSync}=require("node:fs");
const {spawnSync}=require("node:child_process");
const {resolve}=require("node:path");

const demo=resolve(__dirname,"../../demo");
const html=readFileSync(resolve(demo,"pdf-tools.html"),"utf8");
const section=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const fragment=resolve(demo,"pdf-batch.js");
const inline=html.split("// Each queued task")[1]?.split("</script>")[0];
const script=inline?.includes("function zipResults(")?"// Each queued task"+inline:
  existsSync(fragment)?readFileSync(fragment,"utf8"):"";
assert.ok(script.includes("function zipResults("),"Queue was not found");

function mount(transport,device={hardwareConcurrency:8,deviceMemory:8}){
  const nodes=new Map(),handoffs=[],next=[],requests=[],prompts=[],downloads=[];
  const el=(tag,cls="",textContent="")=>({
    tag,cls,textContent,children:[],style:{},hidden:false,open:false,
    append(...xs){this.children.push(...xs)},
    insertBefore(item,before){this.children.splice(this.children.indexOf(before),0,item)},
    removeChild(item){this.children.splice(this.children.indexOf(item),1)},
    add(x){this.append(x)},click(){if(this.tag==="a")downloads.push(this.download);return this.onclick?.()},remove(){},
    set id(value){this._id=value;nodes.set(value,this)},get id(){return this._id},
    replaceChildren(...xs){this.children=xs},
    setAttribute(name,value){this[name]=value},removeAttribute(name){delete this[name]},
    before(){},after(){},focus(){this.focused=true},contains(){return false},
    showModal(){this.open=true},close(){this.open=false;this.onclose?.()},
    scrollIntoView(){},classList:{toggle(){}}
  });
  const $=id=>{if(!nodes.has(id))nodes.set(id,el("test"));return nodes.get(id)};
  const request=async(action,items,params,extra)=>{
    requests.push({action,items,params,extra});
    return transport(action,items,params,extra);
  };
  const host={canAdd:()=>true,add:file=>{handoffs.push(file);return true}};
  const api=new Function("$","el","document","Option","request","host","confirm","next","setTimeout","navigator",[
    '"use strict";',
    'let action,activeFile,files=[],busy=false,output=null,previewFile=null,sourcePreview=null;',
    'const controls={},engineState={upload:20*1024**2,batch:20},mimeExt=name=>"."+name.split(".").pop().toLowerCase();',
    'const jpeg=v=>"data:image/jpeg;base64,"+v,zh=false,t=(cn,en)=>zh?cn:en,bytes=String;',
    section("const colors=",'$("brand").append'),
    section("const imageTypes=","const paperSizes="),
    section("function inputChoices(","function initCatalog("),
    section("function command(","function remember("),
    section("function releaseOutput(","function updateRun("),
    'const validateBatch=f=>!f?.issue,options=f=>({pages:f.pages||"",...f.settings}),itemIssue=f=>f.issue||"",fileSize=()=>10;',
    'const chooseFile=f=>{activeFile=f},individually=()=>[];',
    'const updateRun=()=>{},clearAux=()=>{},message=text=>$("message").textContent=text;',
    'const openTool=tool=>{next.push(tool.id);releaseOutput()},appendFiles=items=>next.push(...items);',
    script,
    'return {jobs,blobCRC,zipResults,collectEntries,storedEntries,hasActiveJobs,canLeaveJobs,controls,engineState,get busy(){return busy},',
    'encodeSession,restoreSession,canSnapshot,hasUnsaved,guardUnload,reviewRows,reviewCSV,outputReview,retainedBytes,drawTasks,visibleTasks,retryJobs,',
    'submit(tool,inputs,background=false){action=tool;files=inputs;$("job").onsubmit({preventDefault(){},submitter:$(background?"enqueue":"run")})}};'
  ].join("\n"))($,el,{body:el("body")},function(text,value){return {text,value}},request,host,
    text=>{prompts.push(text);return !!api.accept},next,(fn,delay)=>setTimeout(fn,delay===30000?0:delay),device);
  return Object.assign(api,{$,requests,handoffs,next,prompts,downloads});
}
function response(name,notes=[],payload="payload"){
  return new Response(payload,{headers:{
    "Content-Disposition":"attachment; filename*=UTF-8''"+encodeURIComponent(name),
    "X-PDF-Notes":encodeURIComponent(JSON.stringify(notes))
  }});
}
async function settle(api){
  for(let n=0;n<200&&api.hasActiveJobs();n++)await new Promise(setImmediate);
  assert.equal(api.hasActiveJobs(),false);
}
const pdf=name=>new File(["fake"],name+".pdf");
function pick(api,id,value=true){
  const box=api.$(id);box.checked=value;box.onchange();
}
function filterTasks(api,query,mode=""){
  api.$("taskSearch").value=query;api.$("taskFilter").value=mode;
  api.$("taskSearch").oninput({});
  return api.visibleTasks().map(j=>j.n);
}
function changeTool(api,id,value){
  const select=api.$(id);select.value=value;select.onchange();
}
const officeInput=n=>new File(["input"],n+".docx");
function officeBatch(transport,device){
  const api=mount(transport,device);
  api.engineState.native=true;
  api.$("parallelOffice").checked=true;
  return api;
}
test("two Office conversions overlap, pause honours both, and late results retain their input order",async()=>{
  const gates=Array.from({length:5},()=>Promise.withResolvers());
  const api=officeBatch((type,[f])=>gates[parseInt(f.name)-1].promise);
  api.submit("word-pdf",[1,2,3,4,5].map(officeInput));
  assert.equal(api.requests.length,2);
  assert.notEqual(api.jobs[0].id,api.jobs[1].id);
  assert.match(api.$("foregroundName").textContent,/In parallel.*1\.docx.*2\.docx/);
  assert.match(api.$("queueStatus").textContent,/#1.*#2.*Next #3/);
  api.$("toggleQueue").click();api.$("nextJob-5").click();
  gates[1].resolve(response("2.pdf"));await new Promise(setImmediate);
  assert.equal(api.requests.length,2);assert.equal(api.$("foregroundProgress").value,20);
  api.$("resumeForeground").click();
  assert.equal(api.requests.length,3);assert.equal(api.jobs[4].state,"running");
  gates[4].resolve(response("5.pdf"));await new Promise(setImmediate);
  assert.equal(api.jobs[2].state,"running");
  gates[0].resolve(response("1.pdf"));gates[2].resolve(response("3.pdf"));gates[3].resolve(response("4.pdf"));
  await settle(api);
  assert.equal(api.busy,false);
  assert.deepEqual(api.jobs.map(j=>j.result.file.name),["1.pdf","2.pdf","3.pdf","4.pdf","5.pdf"]);
  assert.deepEqual(api.requests.map(r=>r.items[0].name),["1.docx","2.docx","5.docx","3.docx","4.docx"]);
});
test("batch cancellation signals both IDs, never starts outstanding jobs and discards late replies",async()=>{
  const gate=Promise.withResolvers(),cancel=[];
  const api=officeBatch((type,items,params,extra)=>{
    if(type!=="cancel")return gate.promise;
    cancel.push(extra.headers["X-PDF-Job"]);return Response.json({cancelled:true});
  });
  api.submit("word-pdf",[1,2,3,4].map(officeInput));
  api.$("cancelForeground").click();
  assert.deepEqual(cancel,api.jobs.slice(0,2).map(j=>j.id));
  assert.deepEqual(api.jobs.map(j=>j.state),["stopping","stopping","cancelled","cancelled"]);
  gate.resolve(response("ignored.pdf"));await settle(api);
  assert.ok(api.jobs.every(j=>j.state==="cancelled"&&!j.result));
  assert.equal(api.requests.length,4);assert.equal(api.busy,false);
});
test("one bad conversion does not strand a parallel batch or resubmit successes",async()=>{
  const gate=Promise.withResolvers();
  let bad=true;
  const api=officeBatch(async(type,[f])=>{
    if(f.name==="1.docx")return gate.promise;
    if(f.name==="2.docx"&&bad)throw new Error("conversion failed");
    return response(f.name+".pdf");
  });
  api.submit("word-pdf",[1,2,3].map(officeInput));
  await new Promise(setImmediate);
  assert.deepEqual(api.jobs.map(j=>j.state),["running","failed","ready"]);
  assert.ok(api.busy);
  gate.resolve(response("1.pdf"));await settle(api);
  bad=false;api.retryJobs(api.jobs);await settle(api);
  assert.deepEqual(api.requests.map(r=>r.items[0].name),["1.docx","2.docx","3.docx","2.docx"]);
});
test("large inputs, basic renderer, low resources, full cache and opt-out keep Office jobs serial",async()=>{
  for(const mode of ["large","simple","cores","ram","cache","opt-out","unavailable"]){
    const gate=Promise.withResolvers();
    const api=officeBatch((type,[f])=>f.name==="1.docx"?gate.promise:response("2.pdf"),
      {hardwareConcurrency:mode==="cores"?2:8,deviceMemory:mode==="ram"?2:8});
    const second=officeInput(2);
    if(mode==="large")Object.defineProperty(second,"size",{value:4*1024**2+1});
    if(mode==="simple")second.settings={officeEngine:"simple"};
    if(mode==="opt-out")api.$("parallelOffice").checked=false;
    if(mode==="unavailable")api.engineState.native=false;
    if(mode==="cache"){
      api.submit("delete",[pdf("old")]);await settle(api);
      api.jobs[0].reference={size:256*1024**2};api.requests.length=0;
    }
    api.submit("word-pdf",[officeInput(1),second]);
    assert.equal(api.requests.length,1,mode);
    gate.resolve(response("1.pdf"));await settle(api);
    assert.equal(api.requests.length,2,mode);
  }
});
test("a full result cache holds remaining jobs until explicit resume after cleanup",async()=>{
  const first=Promise.withResolvers();
  const api=mount((a,[f])=>f.name==="1.pdf"?first.promise:response(f.name));
  const file=pdf("1");
  api.submit("rotate",[file,pdf("2"),pdf("3")]);
  // Simulate a large retained reference without allocating hundreds of MiB.
  Object.defineProperty(file,"size",{value:384*1024**2});
  first.resolve(response("1.pdf"));await new Promise(setImmediate);
  assert.deepEqual(api.jobs.map(j=>j.state),["ready","waiting","waiting"]);
  assert.equal(api.$("toggleQueue").disabled,true);
  assert.match(api.$("capacityHint").textContent,/Queue held/);
  api.$("resumeForeground").click();assert.ok(api.$("queue").open);
  api.$("toggleQueue").click();assert.equal(api.requests.length,1);
  api.$("download-1").click();api.$("clearDownloaded").click();
  assert.equal(api.$("toggleQueue").disabled,false);assert.equal(api.requests.length,1);
  api.$("toggleQueue").click();await settle(api);
  assert.equal(api.requests.length,3);assert.ok(api.jobs.every(j=>j.result));assert.equal(api.busy,false);
});
test("clearing a paused batch down to one task keeps that result paired with its own source",async()=>{
  const first=Promise.withResolvers(),second=pdf("B");
  const api=mount((a,[f])=>f===second?response("second.pdf"):first.promise);
  api.submit("rotate",[pdf("A"),second]);
  api.$("toggleQueue").click();first.resolve(response("first.pdf"));await new Promise(setImmediate);
  api.$("download-1").click();api.$("clearDownloaded").click();
  assert.equal(api.jobs.length,1);
  api.$("resumeForeground").click();await settle(api);
  assert.equal(api.jobs[0].reference,second);
  assert.equal(api.$("singleResult").hidden,true);
  assert.equal(api.$("batchResult").hidden,false);
  assert.equal(api.$("download-2").download,"second.pdf");
});
test("pause between files, prioritize across batches and resume with the original output order",async()=>{
  const first=Promise.withResolvers(),last=Promise.withResolvers();
  const api=mount(async(a,[f])=>f.name==="1.pdf"?first.promise:f.name==="3.pdf"?last.promise:response(f.name));
  api.submit("rotate",[pdf("1"),pdf("2")],true);
  api.submit("delete",[pdf("3"),pdf("4")]);
  api.$("toggleQueue").click();
  assert.equal(api.$("resumeForeground").hidden,false);
  assert.equal(api.$("toggleQueue").textContent,"Resume queue");
  api.$("nextJob-3").click();
  assert.match(api.$("queueStatus").textContent,/Next #3/);
  api.$("nextJob-3").click();
  assert.match(api.$("queueStatus").textContent,/Next #2/);
  api.$("nextJob-3").click();
  first.resolve(response("1.pdf"));await new Promise(setImmediate);
  assert.deepEqual(api.jobs.map(j=>j.state),["ready","waiting","waiting","waiting"]);
  assert.equal(api.requests.length,1);assert.ok(api.hasActiveJobs());
  assert.equal(api.canLeaveJobs(),false);
  const old=api.$("task-1"),menu=api.$("next-1");
  api.$("resumeForeground").click();
  assert.equal(api.jobs[2].state,"running");
  assert.match(api.$("foregroundName").textContent,/3\.pdf/);
  api.$("toggleQueue").click();api.$("toggleQueue").click();
  assert.equal(api.requests.length,2);
  assert.equal(api.$("task-1"),old);assert.equal(api.$("next-1"),menu);
  last.resolve(response("3.pdf"));await settle(api);
  assert.deepEqual(api.requests.map(r=>r.items[0].name),["1.pdf","3.pdf","2.pdf","4.pdf"]);
  assert.deepEqual(api.jobs.map(j=>j.result.file.name),["1.pdf","2.pdf","3.pdf","4.pdf"]);
  assert.equal(api.$("queueControls").hidden,true);
  assert.equal(api.busy,false);assert.equal(api.$("remove-3").disabled,false);
});
test("cancel waiting across filters only after confirmation, without cancelling the current conversion",async()=>{
  const first=Promise.withResolvers();
  const api=mount(async(a,[f])=>f.name==="1.pdf"?first.promise:response(f.name));
  api.submit("rotate",[pdf("1"),pdf("2")],true);
  api.submit("delete",[pdf("3"),pdf("4")]);
  api.$("toggleQueue").click();api.$("nextJob-4").click();
  filterTasks(api,"#2");
  api.$("cancelWaiting").click();
  assert.match(api.prompts.at(-1),/3 waiting.*hidden/);
  assert.equal(api.jobs.filter(j=>j.state==="waiting").length,3);
  api.accept=true;api.$("cancelWaiting").click();
  assert.deepEqual(api.jobs.map(j=>j.state),["running","cancelled","cancelled","cancelled"]);
  assert.equal(api.requests.length,1);assert.equal(api.busy,false);
  assert.equal(api.$("queueControls").hidden,true);
  first.resolve(response("1.pdf"));await settle(api);
  api.retryJobs(api.jobs);await settle(api);
  assert.deepEqual(api.requests.map(r=>r.items[0].name),["1.pdf","2.pdf","3.pdf","4.pdf"]);
});
test("cancelling a priority file falls back to FIFO and pausing never loses a later foreground batch",async()=>{
  const pending=Promise.withResolvers();
  const api=mount(async(a,[f])=>f.name==="a.pdf"?pending.promise:response(f.name));
  api.submit("delete",[pdf("a"),pdf("b"),pdf("c")],true);
  api.$("toggleQueue").click();api.$("nextJob-3").click();
  api.$("cancel-3").click();pending.resolve(response("a.pdf"));await new Promise(setImmediate);
  api.submit("rotate",[pdf("d")]);
  assert.match(api.$("queueStatus").textContent,/Next #2/);
  assert.equal(api.requests.length,1);assert.equal(api.$("resumeForeground").hidden,false);
  api.$("toBackground").click();api.$("toggleQueue").click();await settle(api);
  assert.deepEqual(api.requests.map(r=>r.items[0].name),["a.pdf","b.pdf","d.pdf"]);
  assert.equal(api.jobs[2].state,"cancelled");assert.equal(api.busy,false);
});
test("select across searches and batches, continue in queue order, keep outputs and ask before replacing the workspace",async()=>{
  const api=mount(async(a,[f])=>response("result-"+f.name,[],"%PDF-result"));
  api.submit("delete",[pdf("a"),pdf("abc")]);await settle(api);
  api.submit("rotate",[pdf("合同")]);await settle(api);
  assert.deepEqual(filterTasks(api,"DELETE"),[1,2]);
  assert.deepEqual(filterTasks(api,"合同"),[3]);pick(api,"pickVisible");
  assert.deepEqual(filterTasks(api," #1 "),[1]);pick(api,"pickVisible");
  assert.deepEqual(filterTasks(api,"ReSuLt-a"),[1,2]);
  assert.equal(api.$("pickVisible").indeterminate,true);
  assert.ok(api.$("clearTasks").hidden&&api.$("clearDownloaded").hidden);
  api.$("taskPicked").click();
  assert.deepEqual(api.visibleTasks().map(j=>j.n),[1,3]);
  const choices=api.$("continuePicked").children.map(o=>o.value);
  assert.ok(choices.includes("merge")&&!choices.includes("organize")&&!choices.includes("image-pdf"));
  changeTool(api,"continuePicked","merge");
  assert.equal(api.prompts.length,1);assert.deepEqual(api.next,[]);
  api.accept=true;changeTool(api,"continuePicked","merge");
  assert.deepEqual(api.next,["merge",api.jobs[0].result.file,api.jobs[2].result.file]);
  assert.equal(api.jobs.length,3);assert.equal(api.requests.length,3);
  assert.equal(api.hasUnsaved(),true);assert.deepEqual(api.handoffs,[]);
});
test("picked ZIP, session and download filters reflect only the chosen ready results",async()=>{
  const api=mount(async(a,[f])=>response(f.name,[],"%PDF-result"));
  const invalid=pdf("failed");invalid.issue="Out of range";
  api.submit("delete",[pdf("one"),pdf("two"),invalid,pdf("two-b")]);await settle(api);
  assert.deepEqual(filterTasks(api,"","failed"),[3]);
  assert.deepEqual(filterTasks(api,"two","unsaved"),[2,4]);
  pick(api,"pickVisible");
  await api.$("savePicked").click();
  assert.ok(api.hasUnsaved()&&!api.hasUnsaved(api.jobs[0].result.file));
  assert.deepEqual(filterTasks(api,"","downloaded"),[]);
  assert.deepEqual(filterTasks(api,"","ready"),[1,2,4]);
  await api.$("packPicked").click();
  assert.match(api.downloads[0],/\.pdftasks$/);
  assert.match(api.downloads[1],/Delete-pages-2-files-\d{8}-\d{4}\.zip/);
  assert.deepEqual(filterTasks(api,"","downloaded"),[2,4]);
  api.$("clearPicked").click();api.$("resetTaskFilters").click();
  api.$("clearDownloaded").click();assert.deepEqual(api.jobs.map(j=>j.n),[1,3]);
});
test("batch routing respects the common type, total bytes and combined document count without dropping files",async()=>{
  const api=mount(async(a,[f])=>response(f.name));
  api.engineState.batch=2;
  api.submit("rotate",[pdf("a"),pdf("b"),pdf("c")]);await settle(api);
  const ids=()=>api.$("batchNext").children.find(x=>x.id==="continueBatch")?.children.map(x=>x.value);
  assert.ok(ids().includes("crop")&&!ids().includes("merge")&&!ids().includes("organize"));
  const saved=api.jobs.map(j=>j.result.file);
  for(const job of api.jobs)job.result.file={name:"valid.pdf",size:22*1024**2};
  api.engineState.upload=24*1024**2;api.drawTasks();
  assert.equal(ids(),undefined);assert.match(api.$("batchNext").children[0].textContent,/64 MiB/);
  api.jobs.forEach((j,i)=>j.result.file=saved[i]);
  for(const name of ["other.docx","pages.zip"]){
    api.jobs[1].result.file=new File(["file"],name);api.drawTasks();
    assert.equal(ids(),undefined);
  }
  api.jobs[1].result.file=saved[1];api.drawTasks();
  changeTool(api,"continueBatch","crop");
  assert.deepEqual(api.next,["crop",...saved]);
  assert.equal(api.requests.length,3);assert.equal(api.prompts.length,0);
});
test("invalid preflight snapshots cannot loop through retry, corrections resubmit the single task with new settings",async()=>{
  const api=mount(async(a,[f])=>response(f.name));
  const broken=pdf("broken");broken.issue="Out of range";broken.pages="7";
  api.submit("delete",[pdf("ok"),broken]);await settle(api);
  const first=api.jobs[0].result;
  api.retryJobs(api.jobs);assert.equal(api.requests.length,1);
  api.$("editFailed-2").click();assert.equal(api.$("repairTask").hidden,false);
  const retry=()=>api.$("job").onsubmit({preventDefault(){},submitter:api.$("retryCurrent")});
  retry();assert.equal(api.requests.length,1);
  broken.issue="";broken.pages="2";retry();await settle(api);
  assert.equal(api.jobs.length,2);assert.equal(api.requests.length,2);
  assert.deepEqual(api.requests[1].items,[broken]);assert.equal(api.requests[1].params.pages,"2");
  assert.equal(api.jobs[0].result,first);assert.equal(api.jobs[1].state,"ready");
  assert.equal(api.$("repairTask").hidden,true);
});

test("filter and export pending pages without source data, restore all checks including page 1000",async()=>{
  const api=mount(async(action,[file])=>{
    const result=response(file.name,["第 1 页可计入合计的金额 8 笔，待核对 0 笔。","第 3 页图片文字未能检查：秘密"],"%PDF-1.7");
    result.headers.set("X-PDF-Review",JSON.stringify({image:[0,0,0,2],layer:[0,...Array(1000).fill(1)]}));
    return result;
  });
  api.submit("stamp",[pdf("PRIVATE"),pdf("123456")]);
  await settle(api);
  const rows=api.reviewRows();
  assert.equal(rows.length,2002);
  assert.equal(rows.at(-1).page,1000);
  const images=rows.filter(x=>x.kind===10);
  assert.equal(await api.reviewCSV(images).text(),"Task,Category,Page,Count\r\n#1,Unchecked image text,3,2\r\n#2,Unchecked image text,3,2\r\n");
  api.$("pendingReview").click();
  assert.equal(api.$("jobs").children.length,24);
  api.$("nextReviews").click();
  assert.equal(api.$("jobs").children.length,24);
  const set=(id,value)=>{const select=api.$(id);select.value=value;select.onchange()};
  set("reviewKind","10");set("reviewTask","2");
  assert.equal(api.$("jobs").children.length,1);
  api.$("verify-2-10-3").click();
  assert.equal(api.$("exportReview").disabled,true);
  api.$("reviewedTasks").click();
  assert.equal(api.$("jobs").children.length,1);
  const blob=await api.encodeSession(api.jobs);
  assert.ok(!(await blob.text()).includes("秘密"));
  const restored=mount(()=>assert.fail("session must not trigger a conversion"));
  await restored.restoreSession(blob);
  assert.equal(restored.reviewRows().filter(x=>!x.done).length,2001);
  assert.deepEqual(restored.reviewRows().filter(x=>x.done).map(x=>[x.j.n,x.kind,x.page]),[[2,10,3]]);
  restored.drawTasks();restored.$("reviewedTasks").click();restored.$("verify-2-10-3").click();
  const again=mount(()=>assert.fail("no network"));
  await again.restoreSession(await restored.encodeSession(restored.jobs));
  assert.equal(again.reviewRows().some(x=>x.done),false);
});

test("legacy PDT1 snapshots with four or five fields work, invalid review flags never partially restore",async()=>{
  const api=mount(()=>assert.fail("no network"));
  async function session(info){
    const data="%PDF-1.7";
    const records=[["merge",0,"first.pdf",data.length],["stamp",1,"second.pdf",data.length,info]];
    const meta=new TextEncoder().encode(JSON.stringify(records)),payload=new Blob([meta,data,data]);
    const header=new DataView(new ArrayBuffer(12));
    header.setUint32(0,0x50445431);header.setUint32(4,meta.length);header.setUint32(8,await api.blobCRC(payload));
    return new Blob([header,payload]);
  }
  await api.restoreSession(await session([[9,0,3],[11,1,2]]));
  assert.deepEqual(api.reviewRows().map(x=>[x.kind,x.page,x.done]),[[9,0,false],[11,1,false]]);
  for(const row of [[10,3,1,"true"],[11,3,1,1],[11,3,1,true,"PRIVATE"],[-1,0,5,true],[12,1001,1,true],[9,1,0,true]]){
    await assert.rejects(api.restoreSession(await session([row])),/Invalid/);
    assert.equal(api.jobs.length,2);
  }
  await api.restoreSession(await session([[10,7,1,true],[12,2,5,false]]));
  assert.deepEqual(api.reviewRows().filter(x=>x.done).map(x=>x.j.n),[4]);
  assert.equal(api.requests.length,0);
});

test("review progress only adds a boolean to known rows, never free text, inputs or checked keys",async()=>{
  const api=mount(async()=>{
    const res=response("output.pdf",["第 1 页待核对 1 笔，金额 47,308.26，私人备注"],"%PDF-1.7 output");
    res.headers.set("X-PDF-Review",JSON.stringify({amount:[0,1]}));return res;
  });
  api.submit("pdf-excel",[new File(["PRIVATE SOURCE"],"secret.pdf")]);await settle(api);
  api.jobs[0].checkedPages=new Set(["11-1","secret.pdf","PASSWORD","12-8"]);
  const blob=await api.encodeSession(api.jobs),bytes=await blob.arrayBuffer(),len=new DataView(bytes).getUint32(4);
  const manifest=JSON.parse(new TextDecoder().decode(new Uint8Array(bytes,12,len)));
  assert.deepEqual(manifest[0][4],[[11,1,1,true]]);
  assert.doesNotMatch(await blob.text(),/PRIVATE|secret|PASSWORD|47,308|私人备注/);
  assert.equal(await api.reviewCSV(api.reviewRows()).text(),"Task,Category,Page,Count\r\n#1,Amounts stored as text,1,1\r\n");
});

test("capacity shares the submission budget, deduplicates objects, and cleanup only removes downloaded outputs",async()=>{
  const api=mount(async(a,[f])=>response(f.name,[],"%PDF-x"));
  const MiB=1024**2;
  api.submit("delete",[pdf("first"),pdf("other")]);await settle(api);
  const [first,other]=api.jobs,ref={size:288*MiB-12};
  first.reference=ref;other.reference=ref;api.drawTasks();
  assert.equal(api.$("capacityBar").max,384*MiB);
  assert.equal(api.$("capacityBar").value,288*MiB);
  assert.equal(api.$("capacityHint").hidden,true);
  ref.size+=1;api.drawTasks();
  assert.equal(api.$("capacityHint").hidden,false);
  assert.match(api.$("capacityText").textContent,/288\.0 \/ 384 MiB/);
  await api.$("saveSnapshot").click();
  assert.equal(api.$("clearDownloaded").disabled,true);
  api.$("download-1").click();
  assert.equal(api.$("clearDownloaded").disabled,false);
  api.$("clearDownloaded").click();
  assert.deepEqual(api.jobs,[other]);
  assert.equal(api.$("capacityBar").value,ref.size+6);
  assert.equal(api.$("capacityHint").hidden,true);
  assert.equal(api.$("clearDownloaded").disabled,true);
  await api.$("batchDownload").click();
  api.$("clearDownloaded").click();
  assert.equal(api.jobs.length,0);
  assert.equal(api.$("capacityBar").value,0);
});

test("cleaning a downloaded foreground result releases its link but leaves failed and running jobs",async()=>{
  const pending=Promise.withResolvers();
  const api=mount(async(a,[f])=>f.name==="wait.pdf"?pending.promise:response(f.name,[],"%PDF-x"));
  const bad=pdf("failed");bad.issue="invalid";
  api.submit("delete",[bad],true);await settle(api);
  api.submit("delete",[pdf("ready")]);await settle(api);
  api.$("download").click();api.$("clearDownloaded").click();
  assert.equal(api.$("result").hidden,true);assert.equal(api.retainedBytes(),bad.size);
  api.submit("delete",[pdf("again")],true);await settle(api);
  api.submit("delete",[pdf("wait")],true);
  api.$("download-3").click();api.$("clearDownloaded").click();
  assert.deepEqual(api.jobs.map(j=>j.state),["failed","running"]);
  pending.resolve(response("out.pdf"));await settle(api);
  assert.equal(api.hasUnsaved(),true);
});

test("invalid counts and unknown categories cannot reach the CSV",()=>{
  const api=mount(()=>{});
  const data={amount:[0,-1,2,"4",1.2,1000001],image:[false,0,null],footer:[0,1],raw:["=value"],mark:Array(1002).fill(1)};
  assert.deepEqual(api.outputReview(new Headers({"X-PDF-Review":JSON.stringify(data)})),[[11,2,2],[12,1,1]]);
  assert.deepEqual(api.outputReview(new Headers({"X-PDF-Review":"not JSON"})),[]);
});

test("OCR checks count lines by page but never serialize transient boxes or text",async()=>{
  const api=mount(async()=>{
    const res=response("result.docx",["第 2 页有 2 处 OCR 文字置信度低，请对照原件。"],"PK\x03\x04fixture");
    res.headers.set("X-PDF-Review",JSON.stringify({ocr:[0,0,2],unread:[0,1]}));
    res.headers.set("X-PDF-OCR-Boxes",JSON.stringify([
      [2,317,502,395,711],[2,0,0,1000,1000],[2,-1,0,10,10],[1,10,10,5,3],[1,0,0,1,"text"],[0,0,0,1,1]
    ]));
    return res;
  });
  api.submit("pdf-word",[pdf("scan")]);await settle(api);
  const job=api.jobs[0];
  assert.deepEqual([...job.ocrBoxes],[[2,[[317,502,395,711],[0,0,1000,1000]]]]);
  assert.deepEqual(api.reviewRows().map(r=>[r.kind,r.page,r.n]),[[16,1,1],[15,2,2]]);
  const csv=await api.reviewCSV(api.reviewRows()).text();
  assert.match(csv,/Low-confidence OCR,2,2/);assert.match(csv,/Incomplete OCR,1,1/);
  job.checkedPages=new Set(["15-2"]);
  const snapshot=await api.encodeSession([job]);
  assert.doesNotMatch(await snapshot.text(),/317|置信度低|scan\.pdf/);
  const restored=mount(()=>{throw new Error("network")});
  await restored.restoreSession(snapshot);
  assert.equal(restored.jobs[0].ocrBoxes,undefined);
  assert.deepEqual(restored.reviewRows().map(r=>r.done),[false,true]);
});

test("independent jobs snapshot inputs, keep successes and retry the failed file only",async()=>{
  const a=pdf("first"),b=pdf("second");a.pages="1";b.pages="2";
  let fail=true;
  const api=mount(async(action,[file])=>{
    if(file===b&&fail)throw new Error("No second page");
    return response(file.name,["1 页"]);
  });
  api.submit("delete",[a,b]);b.pages="9";
  await settle(api);
  assert.deepEqual(api.jobs.map(j=>j.state),["ready","failed"]);
  assert.deepEqual(api.requests.map(r=>r.params.pages),["1","2"]);
  assert.deepEqual(api.jobs[0].notes,["1 页"]);
  assert.equal(api.jobs[1].error,"No second page");
  assert.equal(api.$("queue").open,false);
  assert.equal(api.$("result").hidden,false);
  assert.equal(api.$("batchSummary").textContent,"1 / 2 ready · 1 failed · 0 cancelled");
  assert.equal(api.$("batchDownload").disabled,false);
  api.$("batchDetails").click();
  assert.equal(api.$("queue").open,true);
  assert.equal(api.canLeaveJobs(),false);
  assert.equal(api.prompts.length,1);
  fail=false;api.$("retry-2").onclick();await settle(api);
  assert.deepEqual(api.requests.map(r=>r.params.pages),["1","2","2"]);
  assert.deepEqual(api.jobs.map(j=>j.state),["ready","ready"]);
  assert.equal(api.$("batchSummary").textContent,"2 / 2 ready · 0 failed · 0 cancelled");
  assert.equal(api.handoffs.length,0);
  api.$("download-1").onclick();
  api.$("send-2").onclick();
  assert.deepEqual(api.handoffs,[api.jobs[1].result.file]);
  assert.equal(api.prompts.length,1);
  api.$("clearTasks").onclick();assert.equal(api.jobs.length,2); // decline discarding the second output
  api.$("download-2").onclick();
  api.$("clearTasks").onclick();assert.equal(api.jobs.length,0);
  assert.equal(api.$("result").hidden,true);
});
test("foreground progress can detach without resubmitting or overwriting the next result",{timeout:5000},async()=>{
  const pending=Promise.withResolvers(),progress=Promise.withResolvers();
  const api=mount(async(action,[file])=>{
    if(action==="progress"){progress.resolve();return Response.json({active:true,percent:41})}
    return file.name==="first.pdf"?pending.promise:response("next.pdf");
  });
  api.submit("delete",[pdf("first")]);
  assert.equal(api.busy,true);
  assert.equal(api.$("foreground").hidden,false);
  assert.match(api.$("foregroundName").textContent,/first\.pdf/);
  await progress.promise;await new Promise(setImmediate);
  assert.equal(api.$("foregroundProgress").value,41);
  assert.equal(api.$("foregroundPercent").textContent,"41%");
  api.$("toBackground").click();
  assert.equal(api.busy,false);
  assert.equal(api.$("foreground").hidden,true);
  assert.equal(api.jobs[0].state,"running");
  api.submit("stamp",[pdf("second")]);
  assert.match(api.$("foregroundName").textContent,/Waiting.*second\.pdf/);
  pending.resolve(response("first.pdf"));
  await settle(api);
  assert.deepEqual(api.requests.filter(r=>r.action!=="progress").map(r=>r.action),["delete","stamp"]);
  assert.equal(api.$("download").download,"next.pdf");
  assert.equal(api.$("queue").open,false);
});
test("cancel the foreground batch only, retaining successes and suppressing late results",async()=>{
  const pending=Promise.withResolvers();
  const api=mount(async(action,[file])=>{
    if(action==="cancel")return Response.json({cancelled:true});
    return file.name==="slow.pdf"?pending.promise:response(file.name);
  });
  api.submit("stamp",[pdf("done"),pdf("slow"),pdf("waiting")]);
  await new Promise(setImmediate);
  assert.match(api.$("foregroundName").textContent,/2 \/ 3.*slow\.pdf/);
  api.$("cancelForeground").click();
  assert.deepEqual(api.jobs.map(j=>j.state),["ready","stopping","cancelled"]);
  assert.equal(api.requests.at(-1).action,"cancel");
  assert.equal(api.requests.at(-1).extra.headers["X-PDF-Job"],api.jobs[1].id);
  assert.equal(api.$("cancelForeground").disabled,true);
  pending.resolve(response("cancelled.pdf"));await settle(api);
  assert.equal(api.busy,false);
  assert.equal(api.jobs[1].result,undefined);
  assert.equal(api.$("batchSummary").textContent,"1 / 3 ready · 0 failed · 2 cancelled");
  assert.equal(api.$("queue").open,false);
  assert.equal(api.requests.length,3);
});
test("a waiting batch can be cancelled without signalling another running task",async()=>{
  const pending=Promise.withResolvers();
  const api=mount(()=>pending.promise);
  api.submit("delete",[pdf("other")],true);
  api.submit("stamp",[pdf("A"),pdf("B")]);
  api.$("cancelForeground").click();
  assert.equal(api.busy,false);
  assert.equal(api.$("batchDownload").disabled,true);
  assert.deepEqual(api.jobs.map(j=>j.state),["running","cancelled","cancelled"]);
  assert.equal(api.requests.length,1);
  pending.resolve(response("other.pdf"));await settle(api);
  assert.equal(api.$("batchSummary").textContent,"0 / 2 ready · 0 failed · 2 cancelled");
});
test("inline ZIP saves only the displayed batch and handoff keeps other undownloaded tasks",async()=>{
  const api=mount(async(action,[file])=>response(file.name));
  api.submit("delete",[pdf("older")],true);await settle(api);
  const invalid=pdf("invalid");invalid.issue="Empty selection";
  api.submit("stamp",[pdf("new"),invalid]);await settle(api);
  api.$("send-2").click();
  assert.equal(api.handoffs.length,1);
  assert.equal(api.prompts.length,0);
  await api.$("batchDownload").click();
  assert.equal(api.downloads.length,1);
  assert.match(api.downloads[0],/^Stamp-PDF-1-file-\d{8}-\d{4}\.zip$/);
  assert.equal(api.hasUnsaved(),true);
  assert.equal(api.hasUnsaved(api.jobs[0].result.file),false);
  assert.equal(api.$("queue").open,false);
});
test("cancel an inline or selected ZIP without marking anything downloaded, then package again",async()=>{
  const api=mount(async(a,[f])=>response(f.name,[],"%PDF-test"));
  api.submit("rotate",[pdf("first"),pdf("second")]);await settle(api);
  const inline=api.$("batchDownload").click();
  assert.ok(api.hasActiveJobs());
  api.$("cancelBatchPack").click();await inline;
  assert.match(api.$("batchStatus").textContent,/cancelled/i);
  assert.deepEqual(api.downloads,[]);
  assert.ok(api.hasUnsaved()&&api.$("clearDownloaded").disabled);
  pick(api,"pickVisible");
  const selected=api.$("packPicked").click();
  api.$("cancelPack").click();await selected;
  assert.equal(api.hasActiveJobs(),false);assert.deepEqual(api.downloads,[]);
  await api.$("packPicked").click();assert.equal(api.downloads.length,1);
  assert.equal(api.hasUnsaved(),false);
});
test("ZIP byte updates include partial files, support aborts and leave CRC verification intact",async()=>{
  const api=mount(()=>assert.fail("no transport"));
  const block=512*1024,file=new Blob([new Uint8Array(block*2+7).fill(23)]);
  const progress=[];
  const entries=[{name:"test.pdf",file}];
  const zip=await api.zipResults(entries,()=>{},n=>progress.push(n));
  assert.deepEqual(progress,[block,block,7]);
  const [entry]=await api.storedEntries(zip);
  assert.equal(entry.crc,await api.blobCRC(file));
  let touched=0;
  await assert.rejects(api.zipResults(entries,()=>{},n=>{touched+=n;throw Error("cancelled")}),/cancelled/);
  assert.equal(touched,block);
});
test("a server archive uses the same localized output name in the foreground and Tasks",async()=>{
  const api=mount(async()=>{
    const res=response("PDF-tools.zip");
    res.headers.set("X-PDF-Output-Count","3");
    return res;
  });
  api.submit("split",[pdf("PRIVATE")]);await settle(api);
  const name=api.$("download").download;
  assert.match(name,/^Split-PDF-3-files-\d{8}-\d{4}\.zip$/);
  assert.equal(api.$("download-1").download,name);
  assert.equal(api.jobs[0].result.file.name,name);
});
test("session round trip retains only completed output bytes and never runs an imported job",async()=>{
  const api=mount(async()=>response("排版.pdf",["PRIVATE NOTE"],"%PDF-1.5 output"));
  api.submit("merge",[new File(["raw source"],"secret.pdf"),pdf("b")]);await settle(api);
  const e={preventDefault(){this.stopped=true}};
  api.guardUnload(e);assert.ok(e.stopped);
  api.jobs[0].params={password:"NEVER_SAVE",newPassword:"NEVER_SAVE"};
  const blob=await api.encodeSession(api.jobs);
  assert.doesNotMatch(await blob.text(),/NEVER_SAVE|raw source|secret\.pdf|PRIVATE NOTE/);
  const dest=mount(async()=>assert.fail("external action"));
  assert.equal(await dest.restoreSession(blob),1);
  assert.equal(dest.hasUnsaved(),false);
  assert.equal(dest.jobs[0].result.file.name,"排版.pdf");
  assert.equal(await dest.jobs[0].result.file.text(),"%PDF-1.5 output");
  assert.deepEqual(dest.handoffs,[]);
  const x={preventDefault(){this.stopped=true}};dest.guardUnload(x);assert.ok(!x.stopped);
  for(const bad of [blob.slice(0,-1),new Blob(["bad"]),new Blob([blob.slice(0,-1),"X"])]){
    await assert.rejects(dest.restoreSession(bad));
    assert.equal(dest.jobs.length,1);
  }
  for(const name of ["../draft.pdf","unsafe.exe","wrong.png"]){
    const job={...api.jobs[0],result:{file:new File(["%PDF-1.6"],name)}};
    await assert.rejects(dest.restoreSession(await api.encodeSession([job])));
  }
  assert.equal(dest.jobs.length,1);
});
test("unchanged PDF compression and unsuccessful inputs are excluded from session files",async()=>{
  const api=mount(async()=>response("a.pdf",[],"%PDF-identical"));
  api.submit("compress",[new File(["%PDF-identical"],"a.pdf")]);await settle(api);
  assert.ok(!api.canSnapshot(api.jobs[0]));
  assert.ok(api.$("saveSnapshot").disabled);
  assert.ok(!api.canSnapshot({state:"failed",items:[pdf("failed")]}));
  await assert.rejects(api.encodeSession(api.jobs));
});
test("empty selection fails only its own item before transport",async()=>{
  const api=mount(async()=>response("out.pdf"));
  const bad=pdf("unselected"),good=pdf("selected");
  bad.issue="Choose pages";good.pages="2";
  api.submit("delete",[bad,good]);await settle(api);
  assert.deepEqual(api.jobs.map(j=>j.state),["failed","ready"]);
  assert.equal(api.jobs[0].error,"Choose pages");
  assert.equal(api.requests.length,1);
  assert.equal(api.requests[0].items[0],good);
  assert.equal(api.requests[0].params.pages,"2");
});
test("combined operations stay atomic and foreground notes reach the result",async()=>{
  for(const action of ["merge","insert","invoice","image-pdf"]){
    const api=mount(async()=>response("out.pdf",["已完成 2 页"]));
    api.submit(action,[pdf("a"),pdf("b")]);await settle(api);
    assert.equal(api.requests.length,1);assert.equal(api.requests[0].items.length,2);
    assert.equal(api.$("outputNotes").children[0].textContent,"Completed 2 pages.");
    assert.deepEqual(api.jobs[0].notes,["已完成 2 页"]);
    assert.equal(api.canLeaveJobs(),false);api.$("download").onclick();assert.equal(api.canLeaveJobs(),true);
    api.$("work").hidden=true;const select=api.$("next-1");select.value="delete";select.onchange();
    assert.deepEqual(api.next,["delete",api.jobs[0].result.file]);
    assert.equal(api.handoffs.length,0);
  }
});
test("single results offer contextual PDF shortcuts and the remaining compatible tools",async()=>{
  for(const [tool,ids] of [
    ["merge",["compress","numbers","watermark"]],
    ["image-pdf",["compress","numbers","watermark"]],
    ["word-pdf",["compress","numbers","encrypt"]],
    ...["compress","crop","rotate"].map(tool=>[tool,["merge","stamp","pdf-image"]])
  ]){
    const api=mount(async()=>response("ready.PDF"));
    api.submit(tool,tool==="merge"?[pdf("a"),pdf("b")]:[pdf("source")]);await settle(api);
    assert.equal(api.$("continueResult").hidden,false);
    const children=api.$("resultTools").children,more=children.at(-1);
    assert.deepEqual(children.slice(0,-1).map(b=>b.id),ids.map(id=>"continue-"+id));
    assert.ok(children.slice(0,-1).every(b=>b.type==="button"));
    assert.equal(more.id,"continueMore");
    assert.equal(more["aria-label"],"More compatible tools");
    const remaining=more.children.slice(1).map(o=>o.value);
    assert.ok(remaining.includes("delete")&&!remaining.includes("word-pdf"));
    assert.ok(ids.every(id=>!remaining.includes(id)));
    assert.deepEqual([...ids,...remaining].sort(),api.$("next-1").children.slice(1).map(o=>o.value).sort());
    api.controls.password={value:"PRIVATE"};
    if(tool==="rotate"){more.value="delete";more.onchange()}
    else children[0].click();
    assert.deepEqual(api.next,[tool==="rotate"?"delete":ids[0],api.jobs[0].result.file]);
    assert.equal(api.$("resultTools").children.length,0);
    assert.equal(api.$("queue").open,false);
    assert.equal(api.prompts.length,0);
    assert.equal(api.requests.length,1);
    assert.equal(api.handoffs.length,0);
    assert.equal(api.hasUnsaved(),true);
  }
});
test("Office and image outputs offer only the matching tool, ZIP and oversized outputs stay downloadable",async()=>{
  for(const [name,next] of [["a.PNG","image-pdf"],["a.docx","word-pdf"],["a.xlsx","excel-pdf"],["a.pptx","ppt-pdf"],
    ["result.zip",null],["large.pdf",null]]){
    const api=mount(async()=>response(name));
    if(name==="large.pdf")api.engineState.upload=3;
    api.submit("pdf-image",[pdf("source")]);await settle(api);
    assert.equal(api.$("download").download,name);
    assert.equal(api.$("continueResult").hidden,!next);
    assert.deepEqual(api.$("resultTools").children.map(b=>b.id),next?["continue-"+next]:[]);
    if(next){
      api.$("continue-"+next).click();
      assert.deepEqual(api.next,[next,api.jobs[0].result.file]);
    }
  }
});
test("task switching still confirms edits and the last unsaved link survives task removal",async()=>{
  const api=mount(async()=>response("out.pdf"));
  api.submit("crop",[pdf("source")]);await settle(api);
  const file=api.jobs[0].result.file,url=api.$("download").href;
  api.$("tasks").click();
  const sel=api.$("next-1");sel.value="merge";sel.onchange();
  assert.match(api.prompts.at(-1),/replace the current edits/);
  assert.deepEqual(api.next,[]);
  api.accept=true;api.$("remove-1").click();api.$("dismiss").click();
  assert.equal(api.jobs.length,0);
  api.$("continue-merge").click();
  assert.deepEqual(api.next,[]);
  assert.ok(api.$("download").focused);
  assert.equal(api.$("download").href,url);
  assert.equal(api.hasUnsaved(),true);
  api.$("download").click();api.$("continue-merge").click();
  assert.deepEqual(api.next,["merge",file]);
});
test("image mark assets stay attached to each job and waiting cancellation is isolated",async()=>{
  const image=new File(["png"],"logo.png");
  const api=mount(async()=>response("out.pdf"));
  api.controls.asset={files:[image]};
  api.submit("stamp",[pdf("x"),pdf("y"),pdf("z")],true);
  api.$("cancel-2").onclick();await settle(api);
  assert.deepEqual(api.jobs.map(j=>j.state),["ready","cancelled","ready"]);
  assert.deepEqual(api.requests.map(r=>r.items[0].name),["x.pdf","z.pdf"]);
  for(const req of api.requests)assert.equal(req.items[1],image);
  api.$("retry-2").onclick();await settle(api);
  assert.equal(api.requests[2].items[1],image);
  assert.equal(api.requests[2].items[0].name,"y.pdf");
});
test("local ZIP extraction and packaging preserve UTF-8, CRC, directory boundaries and collisions",async()=>{
  const api=mount(()=>{throw new Error("Unexpected request")});
  assert.equal(await api.blobCRC(new Blob(["123456789"])),0xcbf43926);
  const entries=[{name:"第1页.png",file:new Blob(["I"])},{name:"第2页.png",file:new Blob(["II"])}];
  const nested=await api.zipResults(entries,()=>{});
  const jobs=["样例.pdf","样例.pdf"].map(source=>({action:"images",source,result:{file:new File([nested],"PDF-tools.zip")}}));
  jobs.push({action:"images",source:"单图.pdf",result:{file:new File(["III"],"only.png")}});
  const archive=await api.zipResults(await api.collectEntries(jobs),()=>{});
  const check=spawnSync("python",["-B","-X","utf8","-c",
    "import io,sys,zipfile,json; z=zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())); assert z.testzip() is None; print(json.dumps({n:z.read(n).decode() for n in z.namelist()}))"],
    {input:Buffer.from(await archive.arrayBuffer())});
  assert.equal(check.status,0,String(check.stderr));
  assert.deepEqual(JSON.parse(check.stdout),{"样例/第1页.png":"I","样例/第2页.png":"II",
    "样例 (2)/第1页.png":"I","样例 (2)/第2页.png":"II","单图/only.png":"III"});
  const badZip=await api.zipResults([{name:"../escape.png",file:new Blob(["X"])}],()=>{});
  assert.deepEqual(await api.storedEntries(badZip),[]);
  await assert.rejects(()=>api.zipResults([{...entries[0],crc:1}],()=>{}),/verification/);
});

test("downloading outputs never saves new checks or lets quick cleanup discard them",async()=>{
  const api=mount(async(a,[f])=>response(f.name,["第 1 页待核对 1 笔。"],"%PDF-result"));
  api.submit("pdf-excel",[pdf("one"),pdf("two")]);await settle(api);
  await api.$("saveSnapshot").click();
  assert.equal(api.hasUnsaved(),false);
  api.$("pendingReview").click();api.$("verify-1-11-1").click();
  api.$("allTasks").click();api.$("download-1").click();
  assert.equal(api.hasUnsaved(),true);
  assert.equal(api.$("clearDownloaded").disabled,true);
  assert.match(api.$("capacityHint").textContent,/unsaved review/i);
  await api.$("batchDownload").click();
  api.$("clearDownloaded").click();
  assert.deepEqual(api.jobs.map(j=>j.n),[1]);
  assert.equal(api.prompts.length,0);
  const event={preventDefault(){this.cancelled=true}};
  api.guardUnload(event);assert.ok(event.cancelled);
  assert.equal(api.canLeaveJobs(),false);
  api.$("remove-1").click();api.$("clearTasks").click();
  assert.equal(api.jobs.length,1);
  assert.equal(api.prompts.length,3);
  for(const prompt of api.prompts)assert.match(prompt,/unsaved review/i);
  await api.$("saveSnapshot").click();
  assert.equal(api.hasUnsaved(),false);
  assert.equal(api.$("clearDownloaded").disabled,false);
  api.$("clearDownloaded").click();
  assert.equal(api.jobs.length,0);
});

test("restored checks compare by identity and undoing edits clears the warning",async()=>{
  const api=mount(()=>assert.fail("no transport"));
  const session=await api.encodeSession([{
    group:{},action:"stamp",review:[[9,1,1],[9,2,1]],checkedPages:new Set(["9-1"]),
    result:{file:new File(["%PDF-1.7"],"checked.pdf")}
  }]);
  await api.restoreSession(session);api.drawTasks();
  assert.equal(api.hasUnsaved(),false);
  const toggle=(mode,page)=>{api.$(mode).click();api.$("verify-1-9-"+page).click()};
  toggle("reviewedTasks",1);
  assert.equal(api.hasUnsaved(),true);
  toggle("pendingReview",2);
  assert.equal(api.hasUnsaved(),true);
  toggle("pendingReview",1);toggle("reviewedTasks",2);
  assert.equal(api.hasUnsaved(),false);
  assert.equal(api.$("capacityHint").hidden,true);
  toggle("reviewedTasks",1);
  api.$("allTasks").click();api.accept=true;api.$("clearTasks").click();
  assert.equal(api.jobs.length,0);assert.equal(api.prompts.length,1);
});

test("oversized session metadata advises smaller batches without clearing checks or the save guard",async()=>{
  const api=mount(async(a,[f])=>response(f.name,[],"%PDF-result"));
  api.submit("split",Array.from({length:13},(_,n)=>pdf("doc"+n)));await settle(api);
  for(const job of api.jobs)job.review=Array.from({length:1000},(_,n)=>[13,n+1,1]);
  await api.$("batchDownload").click();
  api.$("pendingReview").click();api.$("verify-1-13-1").click();
  await assert.rejects(api.encodeSession(api.jobs),/128 KiB.*fewer tasks/);
  await api.$("saveSnapshot").click();
  assert.equal(api.downloads.length,1);
  assert.equal(api.hasActiveJobs(),false);
  assert.equal(api.hasUnsaved(),true);
  assert.equal(api.jobs.length,13);
  assert.deepEqual(api.reviewRows().filter(x=>x.done).map(x=>x.key),["13-1"]);
  api.$("allTasks").click();pick(api,"pickTask-1");
  await api.$("savePicked").click();
  assert.match(api.downloads.at(-1),/\.pdftasks$/);
  assert.equal(api.hasUnsaved(),false);
  assert.equal(api.jobs.length,13);
  assert.equal(api.requests.length,13);
});
