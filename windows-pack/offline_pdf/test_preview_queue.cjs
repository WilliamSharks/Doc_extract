// Exercise the UI's real transport using only an in-memory local host.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const {runInNewContext}=require("node:vm");
const page=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
const source=page.slice(page.indexOf("let helperCount=0;"),page.indexOf("let windowStart=0;"));
function session(post) {
  const context={host:{request:post},FormData,DOMException,setTimeout:fn=>queueMicrotask(fn),
    inFlight:new Map([["job",{id:"job",state:"running"}]]),explain:(message,status)=>String(status)};
  runInNewContext(source,context);
  return {
    state:context.inFlight.get("job"),
    read:(path,valid)=>context.request(path,[],{},{},valid),
    save:()=>context.request("extract",[],{},{headers:{"X-PDF-Job":"job"}})
  };
}
const ok={ok:true,status:200};
test("preview and inspection finish while the export is still running",async()=>{
  const sent=[];
  let finish;
  const app=session(path=>{
    sent.push(path);
    if(path.endsWith("extract"))return new Promise(resolve=>{finish=resolve});
    return ok;
  });
  const pending=app.save();
  try{
    const reads=await Promise.all([app.read("preview"),app.read("inspect")]);
    assert.deepEqual(reads,[ok,ok]);
    assert.deepEqual(sent,["/pdf-tools/extract","/pdf-tools/preview","/pdf-tools/inspect"]);
  }finally{finish(ok)}
  assert.equal(await pending,ok);
});
test("two previews leave a slot for export, stale preview skips upload",async()=>{
  const pending=[],sent=[];
  const app=session(path=>{
    sent.push(path);
    if(path.endsWith("extract"))return ok;
    return new Promise(resolve=>pending.push(resolve));
  });
  const active=[app.read("preview"),app.read("inspect")];
  let current=true;
  const obsolete=assert.rejects(app.read("obsolete",()=>current),{name:"AbortError"});
  const next=app.read("pictures");
  current=false;
  assert.equal(await app.save(),ok);
  assert.deepEqual(sent,["/pdf-tools/preview","/pdf-tools/inspect","/pdf-tools/extract"]);
  pending.shift()(ok);
  await obsolete;
  assert.equal(sent.at(-1),"/pdf-tools/pictures");
  for(const release of pending)release(ok);
  await Promise.all([...active,next]);
});
test("retry only a rejected busy submission, stop immediately if cancelled",async()=>{
  let calls=0;
  const busy=()=>({status:429,body:{cancel:async()=>{}}});
  const app=session(()=>++calls<3?busy():ok);
  assert.equal(await app.save(),ok);
  assert.equal(calls,3);
  calls=0;
  const stopped=session(()=>{calls++;stopped.state.state="stopping";return busy()});
  await assert.rejects(stopped.save(),{name:"AbortError"});
  assert.equal(calls,1);
  calls=0;
  const invalid=session(()=>{calls++;return {status:422,ok:false,json:async()=>({})}});
  await assert.rejects(invalid.save(),/422/);
  assert.equal(calls,1);
});
test("network loss never replays an export that may already have finished",async()=>{
  let calls=0;
  const app=session(()=>{calls++;throw new TypeError("disconnected")});
  await assert.rejects(app.save(),/disconnected/);
  assert.equal(calls,1);
});
