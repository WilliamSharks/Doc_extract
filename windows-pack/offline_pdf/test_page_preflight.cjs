// Exercise real preview and batch guards without opening a browser or converting files.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const {runInNewContext}=require("node:vm");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
function fragment(from,to){
  const start=html.indexOf(from),end=html.indexOf(to,start);
  assert.ok(start>=0&&end>start,from);
  return html.slice(start,end);
}
const t=(cn,en)=>en;
const noop=()=>{};
const batches=fragment("function rememberCover(","function splitBadges(");

test("opening a distant page before loading more thumbnails keeps mixed dimensions aligned",async()=>{
  const sizes=Array.from({length:30},(_,i)=>[420+i,842-i]);
  const ctx={t,$:()=>({}),previewFile:{},activeFile:null,version:1,output:null,
    previewTotal:0,previewBusy:false,thumbs:[],sizes:[],controls:{},updateRun:noop,drawPages:noop,
    resetOrder:noop,liveTool:()=>false,editing:()=>false,drawEditTools:noop,paintRisks:noop,
    proofSerial:0,proofTimer:null,currentPage:30,clearTimeout:noop,setTimeout:fn=>fn(),
    displayImage:(image,dimensions)=>assert.deepEqual(dimensions,sizes[image-1]),
    request:async(type,files,{offset,detail})=>{
      const batch=sizes.slice(offset,offset+(detail?1:12));
      return {json:async()=>({offset,total:sizes.length,sizes:batch,thumbnails:batch.map((_,i)=>offset+i+1)})};
    }};
  runInNewContext(batches+fragment("async function loadPreview(","function movePage(")+
    fragment("function scheduleProof(","function marginBox("),ctx);
  await ctx.loadPreview();
  ctx.scheduleProof(0);
  await ctx.proofTimer;
  assert.deepEqual(ctx.sizes[29],sizes[29]);
  const image={};
  ctx.jpeg=page=>String(page);
  await ctx.fillMissing(image,13);
  assert.equal(image.src,"13");
  const request=ctx.request;
  ctx.request=async()=>{throw Error("Duplicate thumbnail request")};
  await ctx.loadPreview();
  ctx.request=request;
  assert.equal(ctx.thumbs.length,24);
  assert.deepEqual(ctx.sizes[12],sizes[12]);
  assert.deepEqual(ctx.sizes[29],sizes[29]);
  await ctx.loadPreview();
  assert.deepEqual(ctx.sizes,sizes);
});

test("jump cache follows the active preview and ignores late replies across switches",async()=>{
  const nodes=new Map(),$=key=>{
    if(!nodes.has(key))nodes.set(key,{replaceChildren:noop});
    return nodes.get(key);
  };
  const old={},images=[{},{}],requests=[];
  const a={name:"a.pdf"},b={name:"b.pdf"},output={file:{name:"output.pdf"}};
  const ctx={t,$,previewFile:a,output,sourcePreview:null,version:1,previewTotal:30,windowStart:12,
    zoom:false,currentPage:0,selectionAnchor:null,thumbs:["source"],sizes:[[200,300]],order:[2,1],
    clearAux:noop,hideViewer:noop,liveTool:()=>false,loadPreview:noop,drawPages:noop,updateRun:noop,
    mimeExt:()=>".pdf",controls:{password:{value:"source-only"}},jpeg:image=>image,
    request:(type,[file],params,extra,current)=>new Promise((resolve,reject)=>{
      requests.push({file,params,current,reject,finish:(...thumbnails)=>resolve({json:()=>({thumbnails})})});
    })};
  runInNewContext(batches+fragment("function startPreview(","function resetOrder(")+
    "function cached(){return thumbnailBatches.size}",ctx);
  const stale=[ctx.fillMissing(old,13),ctx.fillMissing(old,25)];
  assert.equal(ctx.cached(),2);
  ctx.startPreview(output.file);
  assert.equal(ctx.cached(),0);
  assert.equal(requests[0].current(),false);
  const active=images.map((img,i)=>ctx.fillMissing(img,25+i));
  assert.equal(requests.length,3);
  assert.equal(requests[2].params.password,"");
  requests[0].finish("old");
  requests[1].reject(Error("old failure"));
  await Promise.all(stale);
  assert.equal(old.src,undefined);
  assert.equal(ctx.cached(),1);
  requests[2].finish("output25","output26");
  await Promise.all(active);
  assert.deepEqual(images.map(i=>i.src),["output25","output26"]);
  ctx.startPreview(a);
  assert.equal(ctx.cached(),0);
  assert.deepEqual(ctx.thumbs,["source"]);
  assert.deepEqual(ctx.order,[2,1]);
  assert.equal(ctx.windowStart,12);
  const retry=ctx.fillMissing(old,13);
  assert.equal(requests[3].params.password,"source-only");
  requests[3].reject(Error("transient failure"));
  await retry;
  assert.equal(ctx.cached(),0);
  const first=ctx.fillMissing(old,13);
  ctx.startPreview(b);
  const second=ctx.fillMissing(old,13);
  assert.equal(requests[5].file,b);
  requests[5].finish("b13");
  requests[4].finish("a13");
  await Promise.all([first,second]);
  assert.equal(old.src,"b13");
  ctx.startPreview(null);
  assert.equal(ctx.cached(),0);
});

function mount(action){
  const nodes=new Map(),$=id=>{
    if(!nodes.has(id))nodes.set(id,{children:[],replaceChildren(){this.children=[]},append(row){this.children.push(row)}});
    return nodes.get(id);
  };
  const files=[{name:"A.pdf",total:601},{name:"B.pdf",total:0,fields:{after:1,insertPages:"1"}}];
  const ctx={t,$,action,files,activeFile:files[0],busy:false,previewBusy:false,engineState:{batch:20},
    stateFor:file=>file,describe:()=>({tips:[],parts:[],errors:[]}),replacing:()=>false,
    el:(tag,cls,text)=>({cls,text}),isOfficeInput:()=>false,isOfficeOutput:()=>false,canChoose:()=>false,
    overlayAssets:()=>[],fileSize:()=>1000,refreshOptionState:noop,saveActive:noop,drawImageLayout:noop,
    syncOcrGuide:noop,drawPagePlan:noop};
  runInNewContext(fragment("function combinedPageStatus(","async function checkFiles(")+
    fragment("function updateRun(","function openTool("),ctx);
  return ctx;
}
for(const tool of ["merge","insert","invoice"])test(tool+" checks full originals before processing",()=>{
  const ctx=mount(tool);
  function check(blocked,pattern){
    ctx.updateRun();
    assert.equal(ctx.$("run").disabled,blocked);
    assert.equal(ctx.$("enqueue").disabled,blocked);
    assert.equal(ctx.validateBatch(),!blocked);
    const row=ctx.$("preflight").children[0];
    assert.match(row.text,pattern);
    return row;
  }
  check(true,/Counting/);
  ctx.files[1].total=400;
  assert.equal(check(true,/1001.*1,000/).cls,"alert");
  ctx.files[1].total=399;
  check(false,/1000 \/ 1,000/);
  ctx.files[1].total=0;
  ctx.files[1].error="Inspection unavailable";
  assert.equal(check(false,/unavailable/).cls,"alert");
});
test("independent PDF jobs each have their own allowance",()=>{
  const ctx=mount("compress");
  ctx.files[1].total=600;
  ctx.updateRun();
  assert.equal(ctx.$("run").disabled,false);
  assert.equal(ctx.validateBatch(),true);
  assert.equal(ctx.combinedPageStatus(),undefined);
});

// Run the live request queue, file walker and thumbnail loader. Hold inspection
// responses until the test releases them to reproduce list edits during uploads.
const tick=()=>new Promise(done=>setImmediate(done));
function editor(){
  const calls=[],waiting=[],nodes=new Map(),$=id=>{
    if(!nodes.has(id))nodes.set(id,{replaceChildren(){}});
    return nodes.get(id);
  };
  const app={t,$,FormData,DOMException,version:0,action:"merge",accepts:{},files:[],
    previewFile:null,activeFile:null,output:null,sourcePreview:null,windowStart:0,
    previewTotal:0,previewBusy:false,sizes:[],thumbs:[],controls:{password:{value:""}},
    zoom:false,currentPage:0,selectionAnchor:null,clearAux:noop,hideViewer:noop,
    updateRun:noop,drawPages:noop,resetOrder:noop,liveTool:()=>false,refreshSummary:noop,
    mimeExt:()=>".pdf",records:new WeakMap(),isOfficeOutput:()=>app.estimateOCR||false,
    stateFor:file=>{
      if(!app.records.has(file))app.records.set(file,{});
      return app.records.get(file);
    },
    checkSerial:0,syncSelection:noop,calls,waiting,high:0,
    host:{request:(path,{body})=>{
      const name=body.get("files").name,kind=path.split("/").at(-1);
      const params=JSON.parse(body.get("options"));
      calls.push({kind,name,params});
      const reply=data=>({ok:true,status:200,json:async()=>data});
      if(kind==="preview")return reply({offset:params.offset,total:app.pages||1,
        thumbnails:[app.image||name],sizes:[[300,400]]});
      return new Promise((resolve,reject)=>{
        waiting.push((total=1)=>total===0?reject(Error("transient")):resolve(reply({total,sizes:[[300,400]]})));
        app.high=Math.max(waiting.length,app.high);
      });
    }}};
  runInNewContext(fragment("let sourceReads=","function drawQuick(")+batches+
    fragment("let helperCount=0;","let windowStart=0;")+
    fragment("function startPreview(","function resetOrder(")+
    fragment("async function loadPreview(","function movePage(")+
    "function cache(){return sourceReads&&{bytes:sourceReads.bytes,count:sourceReads.covers.size}}",app);
  app.select=async file=>{app.activeFile=file;app.startPreview(file);await tick()};
  return app;
}
const inputs=names=>Array.from(names,name=>new File(["data"],name+".pdf"));
test("rapid appends and sorts inspect each original once and leave one helper slot for preview",async t=>{
  const app=editor(),files=inputs("ABCD"),walks=[];
  for(const order of ["AB","ABC","CBA","BACD","ACBD"]){
    app.files=[...order].map(name=>files["ABCD".indexOf(name)]);
    walks.push(app.checkFiles());
    await tick();
    if(walks.length>1)app.waiting.shift()?.();
    await tick();
  }
  while(app.waiting.length){app.waiting.shift()();await tick()}
  await Promise.all(walks);
  assert.deepEqual(app.calls.map(c=>c.name).sort(),files.map(f=>f.name));
  assert.equal(app.high,1);
  const count=app.calls.length;
  for(const index of [0,1,0,1,0])await app.select(files[index]);
  const previews=app.calls.slice(count);
  assert.deepEqual(previews.map(c=>c.name),["A.pdf","B.pdf"]);
  t.diagnostic("AB → ABC → CBA → BACD → ACBD: "+count+" inspections, peak "+app.high+
    ". A → B → A → B → A: "+previews.length+" thumbnail requests.");
});
test("a queued inspection does not occupy the interactive preview slot",async()=>{
  const app=editor();
  const [a,b,c]=app.files=inputs("ABC");
  const first=app.inspectSource(a),next=app.inspectSource(b);
  await app.select(c);
  assert.deepEqual(app.calls.map(c=>c.kind),["inspect","preview"]);
  assert.deepEqual([...app.thumbs],["C.pdf"]);
  app.waiting.shift()();await first;
  app.waiting.shift()();await next;
  assert.equal(app.high,1);
});
test("a password or OCR change isolates pending results, stored metadata and failures",async()=>{
  const app=editor();
  app.action="width";
  const [a]=app.files=inputs("A");
  const old=app.checkFiles();
  app.controls.password.value="changed";
  const fresh=app.checkFiles();
  app.waiting.shift()(99);await old;await tick();
  assert.equal(app.stateFor(a).total,0);
  assert.equal(app.calls[1].params.password,"changed");
  app.waiting.shift()(2);await fresh;
  assert.equal(app.stateFor(a).total,2);
  app.estimateOCR=true;
  const ocr=app.checkFiles();
  assert.equal(app.calls[2].params.estimateOCR,true);
  assert.equal(app.stateFor(a).total,0);
  app.waiting.shift()(0);await ocr;
  assert.equal(app.stateFor(a).error,"transient");
  const retry=app.checkFiles();
  app.waiting.shift()(3);await retry;
  assert.equal(app.stateFor(a).total,3);
  assert.equal(app.stateFor(a).error,"");
  await app.select(a);await app.select(a);
  assert.equal(app.calls.filter(c=>c.kind==="preview").length,2);
  assert.equal(app.cache().count,0);
});
test("use the active thumbnail batch for page counts, inspect only when more dimensions are needed",async()=>{
  const app=editor();
  app.action="width";
  const [a]=app.files=inputs("A");
  const active=app.select(a);
  await app.checkFiles();await active;
  assert.deepEqual(app.calls.map(c=>c.kind),["preview"]);
  app.records=new WeakMap();app.pages=40;
  const long=app.select(a),dimensions=app.checkFiles();
  await long;
  assert.deepEqual(app.calls.map(c=>c.kind),["preview","preview","inspect"]);
  app.waiting.shift()(40);await dimensions;
});
test("cover cache enforces file and byte limits, prunes removals and clears on exit",async()=>{
  const app=editor();
  const [a,b,c,d,e]=app.files=inputs("ABCDE");
  for(const file of [a,b,c,d,a,e])await app.select(file);
  assert.equal(app.cache().count,4);
  assert.equal(app.calls.length,5);
  await app.select(b);
  assert.equal(app.calls.length,6);
  app.files=[b];await app.checkFiles();
  assert.equal(app.cache().count,1);
  app.files=[a,b,c,d,e];
  app.image="x".repeat(600000);
  await app.select(a);await app.select(c);
  assert.equal(app.cache().count,1);
  assert.equal(app.cache().bytes,1200000);
  app.image="x".repeat(1048577);
  await app.select(e);await app.select(e);
  assert.equal(app.cache().bytes,1200000);
  assert.equal(app.calls.at(-2).name,"E.pdf");
  assert.equal(app.calls.at(-1).name,"E.pdf");
  app.files=[];await app.checkFiles();
  assert.equal(app.cache(),null);
});
