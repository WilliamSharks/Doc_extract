// Run with node windows-pack/offline_pdf/test_presets.cjs. Exercise the real
// option builders and preset buttons with disposable storage and downloads.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
const fragment=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const script=fragment("const imageTypes=","// A stamp owns")+
  fragment("function command(","function remember(")+fragment("function fillFields(","function activate(");

function mount(){
  const storage=new Map(),nodes=new Map(),downloads=[],prompts=[],events=[];
  const localStorage={
    getItem:key=>storage.get(key)??null,
    setItem:(key,value)=>storage.set(key,value),
    removeItem:key=>storage.delete(key)
  };
  const el=(tag,_,textContent="")=>({
    tag,textContent,children:[],isConnected:true,type:tag==="select"?"select-one":"",
    set id(id){nodes.set(id,this);this._id=id},get id(){return this._id},
    set value(x){this._value=String(x)},get value(){return this._value||""},
    get valueAsNumber(){return this.value===""?NaN:Number(this.value)},
    get options(){return this.children},
    get selectedIndex(){return this.options.findIndex(o=>o.value===this.value)},
    get selectedOptions(){return [this.options[this.selectedIndex]]},
    add(o){this.children.push(o)},
    append(...items){for(const item of items){item.parentElement=this;this.children.push(item)}},
    prepend(item){this.children.unshift(item)},replaceChildren(){this.children=[]},
    querySelector(name){return this.children.find(item=>item.tag===name)},
    setAttribute(){},setCustomValidity(){},click(){this.onclick?.()},
    dispatchEvent(event){events.push([this.id,event.type,event.bubbles])},
    cloneNode(){return {checkValidity:()=>true}}
  });
  const $=id=>nodes.get(id);
  nodes.set("settings",el("div"));
  const api=new Function("$","el","localStorage","Option","URL","setTimeout","confirm",[
    '"use strict";',
    'let activeFile={},defaults,markPoint;',
    'const t=(zh,en)=>en,noop=()=>{},drawEditTools=noop,paint=noop,scheduleProof=noop,',
    'refreshSummary=noop,invoicePresets=noop,fieldsNow=noop,saveStamp=noop,arrangeOptions=noop,markAdvancedPreset=noop;',
    script,
    'return {controls,businessRules,businessBundle,importBusinessBundle,',
    'open(tool,scene=globalBusiness){globalBusiness=scene;action=tool;setupOptions()}};'
  ].join("\n"))($,el,localStorage,function(text,value){return {text,value:String(value)}},
    {createObjectURL:blob=>downloads.push(blob)},()=>{},msg=>{prompts.push(msg);return api.accept});
  return Object.assign(api,{$,storage,localStorage,downloads,prompts,events,
    async load(bundle){const file=$("businessBundleFile");file.files=[new Blob([JSON.stringify(bundle)])];await file.onchange()}
  });
}
const profile="procurement",rotate={tool:"rotate",profile,values:{angle:"180"}};
const key="pdf.business.v1.rotate.procurement";
const bundle=(...presets)=>({version:1,presets});

test("home scene preselects the matching profile without silently overriding edits",()=>{
  const api=mount();
  api.open("width","drawings");
  const scope=api.$("businessScope"),apply=api.$("sceneApply");
  assert.equal(scope.value,"drawings");
  assert.equal(api.controls.width.value,"210");
  api.controls.width.value="237";
  scope.value="expenses";scope.onchange();
  assert.equal(api.controls.width.value,"237");
  assert.match(apply.textContent,/Expenses/);
  assert.deepEqual(api.events,[]);
  scope.value="drawings";scope.onchange();apply.click();
  assert.equal(api.controls.width.value,"420");
  assert.deepEqual(api.events,[["option-width","input",true]]);
  scope.value="expenses";scope.onchange();
  api.open("pdf-word");
  assert.equal(api.$("businessScope").value,"drawings");
  assert.equal(api.controls.conversionMode.value,"auto");
  api.$("sceneApply").click();
  assert.equal(api.controls.conversionMode.value,"layout");
  assert.equal(api.storage.size,0);
});

test("all 26 tool forms match the whitelist and round trip all three profiles without private data",async()=>{
  const src=mount();
  src.storage.set("a23.llm.gateway.config","PRIVATE");
  src.storage.set("pdf.business.v1.encrypt.procurement","PRIVATE");
  src.storage.set("pdf.watermark.style.v1.1","PRIVATE");
  assert.equal(Object.keys(src.businessRules).length,26);
  for(const [tool,rules] of Object.entries(src.businessRules)){
    src.open(tool);
    const scope=src.$("businessScope");
    for(const [name,rule] of Object.entries(rules)){
      const input=src.controls[name];
      assert.ok(input,tool+"."+name);
      assert.equal(rule.accept("PRIVATE"),false);
      if(input.type==="number"){
        assert.ok(rule.accept(input.min)&&rule.accept(input.max));
        for(const bad of [input.min-input.step,input.max+input.step,input.step/2+input.min,String(input.min),Infinity])
          assert.equal(rule.accept(bad),false,tool+"."+name);
      }else if(input.type==="select-one"){
        for(const opt of input.options)assert.ok(rule.accept(opt.value),tool+"."+name+"="+opt.value);
      }else{
        assert.equal(input.type,"checkbox");
        assert.ok(rule.accept(true)&&rule.accept(false)&&!rule.accept(1));
      }
    }
    for(const {value} of scope.options){
      scope.value=value;scope.onchange();
      src.$("businessApply").click();
      assert.match(src.$("businessStatus").textContent,/Applied/,tool+"."+value);
      for(const input of Object.values(src.controls))if(["text","password","file"].includes(input.type))input.value="PRIVATE";
      src.$("businessSave").click();
      assert.match(src.$("businessStatus").textContent,/Saved/,tool+"."+value);
    }
  }
  src.$("businessExportAll").click();
  const raw=await src.downloads[0].text();
  assert.doesNotMatch(raw,/PRIVATE|password|asset|cropBox|pageEdits|frameRanges|ocrRegions|stampPages|"pages"|"text"/);
  const doc=JSON.parse(raw);
  assert.equal(doc.presets.length,78);
  const dest=mount();dest.open("rotate");dest.controls.angle.value="270";
  await dest.load(doc);
  assert.deepEqual(dest.businessBundle(),doc);
  assert.equal(dest.controls.angle.value,"270");
  assert.equal(dest.events.length,0);
  dest.$("businessApply").click();
  assert.equal(dest.controls.angle.value,"90");
  assert.deepEqual(dest.events,[["option-angle","input",true]]);
});

test("invalid records, duplicate keys and oversized files never partially import or export",async()=>{
  const api=mount();api.open("crop");
  const crop={tool:"crop",profile,values:{visibleOnly:true}};
  for(const bad of [
    {...crop,tool:"__proto__"},{...crop,tool:"constructor"},{...crop,tool:"unlock"},{...crop,tool:["crop"]},
    {...crop,profile:"a23.llm"},{...crop,values:{}},{...crop,values:{visibleOnly:"true"}},
    {...crop,values:{visibleOnly:true,cropBox:[0,0,1,1]}},{...crop,password:"PRIVATE"},
    {tool:"width",profile,values:{width:1.05}},{tool:"rotate",profile:"expenses",values:{angle:180}},rotate
  ])assert.throws(()=>api.importBusinessBundle(bundle(rotate,bad)));
  for(const bad of [{...bundle(rotate),version:2},{...bundle(rotate),text:"PRIVATE"},bundle(),bundle(...Array(79).fill(rotate))])
    assert.throws(()=>api.importBusinessBundle(bad));
  const picker=api.$("businessBundleFile");
  picker.files=[new Blob([JSON.stringify(bundle(rotate))," ".repeat(128*1024)])];
  await picker.onchange();
  assert.equal(api.storage.size,0);
  api.storage.set(key,JSON.stringify({angle:"90",password:"PRIVATE"}));
  api.$("businessExportAll").click();
  assert.equal(api.downloads.length,0);
});

test("conflicts require consent, unrelated profiles survive, and a failed write rolls back",()=>{
  const api=mount();api.open("rotate");
  api.$("businessSave").click();
  api.storage.set("pdf.business.v1.rotate.expenses",'{"angle":"270"}');
  const before=new Map(api.storage);
  const doc=bundle(rotate,{tool:"merge",profile,values:{labelMode:"renumber"}},{tool:"width",profile,values:{width:210}});
  assert.equal(api.importBusinessBundle(doc),false);
  assert.equal(api.prompts.length,1);
  assert.deepEqual(api.storage,before);
  api.accept=true;
  const put=api.localStorage.setItem;
  api.localStorage.setItem=(k,v)=>{if(k.includes("width"))throw new Error("quota");put(k,v)};
  assert.throws(()=>api.importBusinessBundle(doc),/quota/);
  assert.deepEqual(api.storage,before);
  api.localStorage.setItem=put;
  assert.ok(api.importBusinessBundle(doc));
  assert.equal(api.storage.get(key),'{"angle":"180"}');
  assert.equal(api.storage.get("pdf.business.v1.rotate.expenses"),'{"angle":"270"}');
});

test("watermark styles and single-tool exports exclude file and form data, only applying changes the form",async()=>{
  const api=mount();api.open("watermark");
  for(const k of ["text","password","pages","asset"])api.controls[k].value="PRIVATE";
  api.$("watermarkSave").click();api.$("watermarkExport").click();api.$("businessExport").click();
  const [style,one]=await Promise.all(api.downloads.map(async b=>JSON.parse(await b.text())));
  assert.doesNotMatch(JSON.stringify([style,one,...api.storage.values()]),/PRIVATE|"pages"|"text":|password|asset/);
  assert.equal(one.tool,"watermark");assert.equal(one.profile,profile);
  assert.equal(api.events.length,0);
  api.controls.angle.value="90";api.$("watermarkApply").click();
  assert.equal(api.controls.angle.value,style.angle);
  assert.deepEqual(api.events,[["option-kind","input",true]]);
  api.storage.set("pdf.watermark.style.v1.1",JSON.stringify({...style,text:"PRIVATE"}));
  api.$("watermarkApply").click();assert.equal(api.events.length,1);
});
