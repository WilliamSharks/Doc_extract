// Run with node --test windows-pack/offline_pdf/test_switch_tool.cjs.
// Use the real file list, option builders and switch guard without a browser.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
const part=(start,end)=>{
  const i=html.indexOf(start),j=html.indexOf(end,i);
  assert.ok(i>=0&&j>i,start);
  return html.slice(i,j);
};
const source=[
  part("const sections=[",'$("brand").append'),part("function inputChoices(","function initCatalog("),
  part("const imageTypes=","const businessNames="),part("let activeFile=null","// Move the original labels"),
  part("function stateFor(","function replacementPlan("),part("let fileUndo=","const geometryTool="),
  part("const margins=","function sortFiles("),part("function foldFiles(",'$("foldFiles").onclick'),
  part("function updateRun(",'window.addEventListener("keydown"'),part("function clearFiles(","// OS file drops"),
  part("function filesChanged(","const pdfToolMessages"),part("function canReplaceWorkspace(","function continueWith(")
].join("\n");
const file=name=>new File(["data"],name);
function mount(zh=false){
  const nodes=new Map(),previews=[],prompts=[];
  const el=(tag,cls,textContent)=>({
    tag,cls,textContent,children:[],files:[],value:"",scrollTop:0,classList:{add(){},toggle(){}},
    set id(id){nodes.set(id,this)},setAttribute(key,value){this[key]=value},
    append(...items){for(const i of items){i.parentElement=this;this.children.push(i)}},
    replaceChildren(...items){this.children=[];this.append(...items)},add(item){this.append(item)},
    before(){},after(){},setCustomValidity(){},focus(){this.focused=true},getBoundingClientRect:()=>({top:0})
  });
  function $(id){if(!nodes.has(id))el("div").id=id;return nodes.get(id)}
  $("catalogMatch").hidden=true;
  const api=new Function("$","el","Option","confirm","previews","zh",[
    '"use strict";',
    'const t=(cn,en)=>zh?cn:en,window={scrollY:57,scrollTo(x,y){this.scrollY=y}},svg=()=>el("svg"),symbol=svg;',
    'const jobs=[],savedFiles=new WeakSet(),noop=()=>{},message=text=>$("message").textContent=text;',
    'let packing=false,repairJob=null,lastTarget;',
    'const combinedPageStatus=noop,bookIssue=noop,drawPages=noop,resetStampStack=noop,saveStamp=noop,businessPresets=noop,',
    'watermarkStyles=noop,arrangeOptions=noop,refreshSummary=noop,paint=noop,drawEditTools=noop,scheduleProof=noop,',
    'rememberTool=noop,clearAux=noop,checkFiles=noop,drawQuick=noop,fileToolbar=noop,iconButton=()=>el("button"),movable=noop,moveFile=noop,',
    'releaseOutput=()=>{output=null},startPreview=f=>{previewFile=f;if(f)previews.push(f)};',
    source,
    'return {controls,previews,pick:chooseFile,clearFiles,appendFiles,stateFor,jobs,savedFiles,foldFiles,edit:recordEdit,',
    'open:id=>openTool(tools.find(t=>t.id===id)),get action(){return action},get files(){return files},',
    'get current(){return activeFile},get home(){return [lastFocus,scrollTop]},',
    'lock(b,p){busy=b;packing=p;updateRun()},result(file){output={file};previewFile=file}};'
  ].join("\n"))($,el,function(text,value){return {text,value}},msg=>{prompts.push(msg);return api.accept},previews,zh);
  const select=$("switchTool");
  return Object.assign(api,{$,select,prompts,
    options:()=>select.children.flatMap(g=>g.children?.map(o=>o.value)||[]),
    switchTo(id){select.value=id;select.onchange();assert.equal(select.value,"")}
  });
}

test("the menu follows the entire file list and counts, including hidden and stale choices",()=>{
  const a=mount(true),pdf=file("one.PDF");
  a.open("rotate");assert.ok(a.select.hidden);
  a.appendFiles([pdf]);
  assert.equal(a.select.children[0].text,"切换工具");
  assert.ok(a.options().includes("organize")&&!a.options().includes("rotate")&&!a.options().includes("merge"));
  a.appendFiles([file("two.pdf")]);
  assert.ok(a.options().includes("merge")&&a.options().includes("insert")&&!a.options().includes("organize"));
  a.switchTo("organize");assert.equal(a.action,"rotate");
  a.appendFiles(Array.from({length:19},(_,i)=>file(i+".pdf")));
  for(const id of ["merge","insert","invoice","word-pdf"])assert.ok(!a.options().includes(id));
  a.switchTo("merge");assert.equal(a.files.length,21);assert.equal(a.action,"rotate");
  a.clearFiles();assert.ok(a.select.hidden);
  for(const [tool,name] of [["word-pdf","source.docx"],["image-pdf","scan.png"]]){
    a.open(tool);a.appendFiles([file(name)]);assert.ok(a.select.hidden);
    a.switchTo("crop");assert.equal(a.action,tool);
  }
});

test("switch keeps original objects, order and active file but drops old settings, assets and passwords",()=>{
  const a=mount(),first=file("same.pdf"),second=file("same.pdf");
  a.open("watermark");a.appendFiles([second,first]);a.pick(first);
  assert.match(a.select["aria-label"],/original files/);
  a.$("fileRows").scrollTop=180;a.foldFiles(true);
  a.stateFor(first).page=8;a.stateFor(first).regions[2]=[0,0,1,1];
  a.controls.pages.value="3";a.controls.password.value="private";a.controls.asset.files=[file("mark.png")];a.edit();
  a.switchTo("rotate");assert.equal(a.action,"watermark");assert.match(a.prompts[0],/current edits/);
  assert.equal(a.controls.password.value,"private");
  a.accept=true;a.switchTo("rotate");
  assert.equal(a.action,"rotate");assert.equal(a.files[0],second);assert.equal(a.files[1],first);
  assert.equal(a.current,first);assert.deepEqual(a.previews,[second,first,first]);
  assert.equal(a.stateFor(first).page,8);assert.deepEqual(a.stateFor(first).regions,{});
  assert.equal(a.$("fileRows").scrollTop,180);assert.ok(a.$("fileRows").hidden);
  assert.equal(a.controls.password.value,"");assert.equal(a.controls.pages.value,"");
  assert.equal(a.controls.asset,undefined);assert.deepEqual(a.home,["tool-watermark",57]);
  a.switchTo("watermark");assert.equal(a.prompts.length,2);
  assert.deepEqual(a.controls.asset.files,[]);assert.equal(a.controls.password.value,"");
});

test("busy work and a removed result block switching, a retained result never replaces the input",()=>{
  const a=mount(),input=file("input.pdf"),output=file("result.pdf");
  a.open("compress");a.appendFiles([input]);
  a.lock(true,false);assert.ok(a.select.disabled);a.switchTo("crop");
  a.lock(false,true);a.switchTo("crop");assert.equal(a.action,"compress");
  a.lock(false,false);a.result(output);a.switchTo("crop");
  assert.equal(a.action,"compress");assert.ok(a.$("download").focused);
  a.jobs.push({result:{file:output}});a.switchTo("crop");
  assert.equal(a.action,"crop");assert.equal(a.current,input);
  assert.equal(a.jobs[0].result.file,output);assert.equal(a.prompts.length,0);
});
