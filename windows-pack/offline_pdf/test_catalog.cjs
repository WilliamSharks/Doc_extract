// Exercise the catalog and OS drop handlers with local, disposable File objects.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
const fragment=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const source=fragment("const sections=[",'$("brand").append')+
  fragment("const recentKey=","function note(")+fragment("const businessNames=","// A bundle can contain")+
  fragment("function command(","function remember(")+fragment("function openTool(",'window.addEventListener("keydown"')+
  fragment("// OS file drops","function filesChanged(");
const sample=name=>new File(["sample"],name);

function mount(saved=null){
  const nodes=new Map(),listeners={},writes=[],uploads=[];
  const el=(tag,cls="",textContent="")=>({
    tag,cls,textContent,children:[],dataset:{},value:"",classList:{add(){},remove(){}},
    set id(id){nodes.set(id,this);this._id=id},get id(){return this._id},
    append(...items){this.children.push(...items)},add(option){this.append(option)},
    replaceChildren(...items){this.children=items},setAttribute(){},before(){},after(){},
    focus(){document.activeElement=this},scrollIntoView(){},click(){if(!this.disabled)this.onclick?.()},
    closest(){return this.dataset.tool?this:null}
  });
  const $=id=>{if(!nodes.has(id))el("div").id=id;return nodes.get(id)};
  for(const id of ["work","catalogMatch","dropHint"])$(id).hidden=true;
  const localStorage={getItem(){if(saved===false)throw Error();return saved},
    setItem(k,v){if(saved===false)throw Error();writes.push([k,v])}};
  const document={addEventListener:(name,fn)=>listeners[name]=fn,querySelector:()=>document.dialog};
  const window={addEventListener(){},scrollTo(){},scrollY:0};
  const api=new Function("$","el","document","window","Option","localStorage","uploads",[
    '"use strict";',
    'const t=(cn,en)=>en,symbol=()=>el("icon"),svg=symbol,session=true;',
    'const engineState={upload:20*1024**2,batch:20},fieldsNow=()=>({}),setupOptions=()=>{};',
    'let activeFile,records,defaults,stamps,activeStamp,advancedGroups;',
    'const clearFiles=()=>{files=[]},appendFiles=list=>uploads.push([action,...list]);',
    source,
    'initCatalog();',
    'return {openTool,tools,get selected(){return catalogSelection},get scene(){return globalBusiness},',
    'setBusy(value){busy=value}};'
  ].join("\n"))($,el,document,window,function(text,value){return {text,value}},localStorage,uploads);
  return Object.assign(api,{$,document,writes,uploads,
    drop(files,target=$("catalog"),type="drop"){
      const dataTransfer={files,types:["Files"]};let prevented=false;
      listeners[type]({dataTransfer,target,preventDefault(){prevented=true}});
      assert.ok(prevented);return dataTransfer.dropEffect;
    },
    cards(){return $("groups").children.flatMap(section=>section.children[1]?.children||[])},
    ids(){return this.cards().map(card=>card.dataset.tool)}
  });
}

test("blank drops filter by extension and count, cards carry the selected PDFs only once",()=>{
  const a=mount(),one=sample("PRIVATE.PDF"),two=sample("two.pdf");
  assert.equal(a.cards().length,28);
  assert.equal(a.drop([one],a.$("catalog"),"dragover"),"copy");
  assert.equal(a.$("dropHint").hidden,false);
  a.drop([one]);
  assert.ok(a.$("dropHint").hidden&&a.$("quickTool").hidden);
  assert.ok(a.ids().includes("organize")&&!a.ids().includes("merge")&&!a.ids().includes("insert"));
  assert.ok(a.cards().every(card=>card.cls.includes("matched")));
  assert.equal(a.uploads.length,0);
  a.drop([one,two]);
  assert.ok(!a.ids().includes("organize")&&a.ids().includes("merge")&&a.ids().includes("insert"));
  a.$("tool-merge").click();a.$("tool-merge").click();
  assert.deepEqual(a.uploads,[["merge",one,two]]);
  assert.equal(a.selected,null);
  a.$("back").click();assert.equal(a.cards().length,28);
  a.$("tool-rotate").click();assert.equal(a.uploads.length,1);
  assert.doesNotMatch(JSON.stringify(a.writes),/PRIVATE|\.pdf/i);
});

test("unique matches give a keyboard entry, and new drops or external tool changes release old selections",()=>{
  const a=mount(),images=[sample("a.JpG"),sample("b.png")],fresh=sample("fresh.gif");
  a.drop(images);assert.deepEqual(a.ids(),["image-pdf"]);
  assert.equal(a.document.activeElement,a.$("quickTool"));
  a.$("quickTool").click();assert.deepEqual(a.uploads,[["image-pdf",...images]]);
  a.$("back").click();a.drop(images);a.drop([fresh],a.$("tool-image-pdf"));
  assert.deepEqual(a.uploads[1],["image-pdf",fresh]);
  a.$("back").click();
  const picker=a.$("catalogPicker");picker.files=[sample("doc.DOC"),sample("doc.docx")];
  picker.onchange({target:picker});assert.deepEqual(a.ids(),["word-pdf"]);
  a.$("clearCatalogFiles").click();
  assert.equal(a.selected,null);assert.equal(a.document.activeElement,a.$("catalogDrop"));
  a.drop(images);a.openTool(a.tools.find(x=>x.id==="rotate"));
  assert.equal(a.selected,null);assert.equal(a.uploads.length,2);
});

test("invalid batches never carry over a prior match and modal or busy states ignore drops",()=>{
  const a=mount(),png=sample("img.png");
  for(const bad of [[png,sample("x.pdf")],[sample("x.docx"),sample("x.xls")],
    [new File([],"empty.pdf")],[sample("bad.txt")],Array(21).fill(png),Array(101).fill(sample("a.pdf"))]){
    a.drop([png]);a.drop(bad);
    assert.ok(a.$("quickTool").hidden&&a.$("catalogStatus").textContent);
    assert.equal(a.selected,null);assert.equal(a.cards().length,28);
  }
  a.drop(Array(21).fill(sample("a.pdf")));
  assert.ok(!a.ids().includes("merge")&&!a.ids().includes("invoice")&&a.ids().includes("rotate"));
  a.$("clearCatalogFiles").click();
  a.document.dialog=true;a.drop([png]);assert.equal(a.selected,null);
  a.document.dialog=false;a.setBusy(true);a.drop([png]);assert.equal(a.selected,null);
  assert.deepEqual(a.uploads,[]);
});

test("recent shortcuts store five unique known IDs, survive storage errors and respect search",()=>{
  const a=mount(JSON.stringify(["rotate","rotate","PRIVATE.pdf","__proto__",null]));
  assert.equal(a.$("recentItems").children.length,1);
  for(const id of ["merge","invoice","numbers","images","rotate","numbers","stamp"]){
    a.$("tool-"+id).click();a.$("back").click();
  }
  assert.deepEqual(JSON.parse(a.writes.at(-1)[1]),["stamp","numbers","rotate","images","invoice"]);
  const next=mount(a.writes.at(-1)[1]);
  next.$("search").value="merge";next.$("search").oninput();
  assert.ok(next.$("recentTools").hidden);
  next.$("search").value="";next.$("search").oninput();
  next.$("recent-rotate").click();next.$("back").click();
  assert.equal(next.document.activeElement.id,"recent-rotate");
  const privateMode=mount(false);
  assert.ok(privateMode.$("recentTools").hidden);
  privateMode.$("tool-crop").click();privateMode.$("back").click();
  assert.equal(privateMode.$("recentItems").children[0].id,"recent-crop");
  assert.equal(privateMode.scene,"");
  privateMode.$("globalBusiness").value="expenses";privateMode.$("globalBusiness").onchange();
  assert.equal(privateMode.scene,"expenses");
  assert.deepEqual(privateMode.writes,[]);
});
