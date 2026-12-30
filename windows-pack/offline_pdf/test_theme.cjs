// Resolve the actual inline startup code against disposable media and storage.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
const init=html.split('<script id="pdf-theme-init">')[1].split("</script>")[0];

function mount({stored,app,osDark=false,blocked=false}={}){
  const root={dataset:{}},events={},writes=[];
  const media={matches:osDark,addEventListener(key,fn){assert.equal(key,"change");this.onchange=fn},
    removeEventListener(key,fn){assert.equal(this.onchange,fn);this.onchange=null}};
  const window={matchMedia:()=>media};
  const parent=app?{pdfWorkspace:{theme:app},matchMedia:()=>media}:window;
  const localStorage={
    getItem(key){assert.equal(key,"pdf.theme.v1");if(blocked)throw Error();return stored},
    setItem(key,value){if(blocked)throw Error();writes.push([key,value])},
    removeItem(key){writes.push([key,null])}
  };
  const theme=new Function("window","parent","document","addEventListener","localStorage",
    init+"\nreturn pdfTheme;")(window,parent,{documentElement:root},(k,fn)=>events[k]=fn,localStorage);
  return {theme,state:root.dataset,writes,events,media,localStorage,workspace:parent.pdfWorkspace};
}

test("system changes, explicit preference across restarts, and blocked storage",()=>{
  const a=mount({stored:"not-a-theme"});
  assert.deepEqual(a.state,{theme:"light",themeMode:"system"});
  a.media.matches=true;a.media.onchange();assert.equal(a.state.theme,"dark");
  a.theme.choose("PRIVATE.pdf");assert.deepEqual(a.writes,[]);
  a.theme.choose("light");
  assert.deepEqual(a.writes,[["pdf.theme.v1","light"]]);
  const b=mount({stored:a.writes[0][1],osDark:true});
  assert.equal(b.state.theme,"light");
  b.events.storage({key:null,newValue:null,storageArea:{}});
  assert.equal(b.state.theme,"light");
  b.events.storage({key:"pdf.theme.v1",newValue:"system",storageArea:b.localStorage});
  assert.equal(b.state.theme,"dark");
  b.media.matches=false;b.media.onchange();assert.equal(b.state.theme,"light");
  const denied=mount({blocked:true});
  denied.theme.choose("dark");
  assert.equal(denied.state.theme,"dark");assert.deepEqual(denied.writes,[]);
});

test("embedded default follows the app, an explicit system choice follows the OS",()=>{
  const a=mount({app:"dark",osDark:false});
  assert.deepEqual(a.state,{theme:"dark",themeMode:"app"});
  a.workspace.theme="light";a.events["pdf-workspace-theme"]();
  assert.equal(a.state.theme,"light");
  a.theme.choose("system");a.workspace.theme="dark";a.events["pdf-workspace-open"]();
  assert.equal(a.state.theme,"light");
  a.theme.choose("app");assert.equal(a.state.theme,"dark");
  assert.deepEqual(a.writes,[["pdf.theme.v1","system"],["pdf.theme.v1",null]]);
  assert.equal(mount({stored:"light",app:"dark"}).state.theme,"light");
  a.events.pagehide({persisted:true});assert.ok(a.media.onchange);
  a.events.pagehide({persisted:false});assert.equal(a.media.onchange,null);
});

function luminance(hex){
  if(hex.length===4)hex="#"+[...hex.slice(1)].map(c=>c+c).join("");
  assert.match(hex,/^#[\da-f]{6}$/i);
  return hex.slice(1).match(/../g).reduce((sum,pair,i)=>{
    const x=parseInt(pair,16)/255;
    return sum+[.2126,.7152,.0722][i]*(x<=.04045?x/12.92:((x+.055)/1.055)**2.4);
  },0);
}
for(const [name,selector] of [["dark",":root{"],["light",':root[data-theme="light"]{']]){
  test(name+" palette provides AA text contrast and visible control boundaries",t=>{
    const section=html.split(selector)[1].split("}")[0];
    const colors=Object.fromEntries([...section.matchAll(/--([a-z-]+):(#[\da-f]+)/gi)].map(m=>[m[1],m[2]]));
    function minimum(fg,bg,threshold){
      let min=Infinity;
      for(const label of fg)for(const surface of bg){
        const x=luminance(colors[label]),y=luminance(colors[surface]);
        const ratio=(Math.max(x,y)+.05)/(Math.min(x,y)+.05);
        assert.ok(ratio>=threshold,label+" on "+surface+" = "+ratio.toFixed(2));
        min=Math.min(min,ratio);
      }
      return min;
    }
    const surfaces=["bg","glow","panel","tint","wash","well","field","warning-wash","warning-hover"];
    const body=minimum(["fg","label","muted","mint","warning","danger","blue","gold","rose","green","violet"],surfaces,4.5);
    const buttons=minimum(["on-mint"],["mint","mint-hover"],4.5);
    const controls=minimum(["control","tint-line","focus"],surfaces,3);
    t.diagnostic("Minimum text "+Math.min(body,buttons).toFixed(2)+":1, control "+controls.toFixed(2)+":1");
  });
}
