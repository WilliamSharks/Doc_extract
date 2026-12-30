// Run in the isolated offline browser profile. Exercise the actual option
// elements and submitted parameters without sending any conversion requests.
async function pdfLayoutFlow(bytes) {
  const all=selector=>[...document.querySelectorAll(selector)];
  const narrow=matchMedia("(max-width:840px)").matches;
  const target="__CASE__".split("-").at(-1);
  root.dataset.renderedWidth=innerWidth;
  check(matchMedia("(forced-colors:active)").matches||target!=="contrast","forced-colors");
  check(target==="wide"?innerWidth>=1280:narrow,"viewport-"+target+"-"+innerWidth);
  check(target!=="phone"||innerWidth<=560,"phone-width");
  const english=target==="narrow";
  check(root.lang===(english?"en":"zh-CN"),"interface-language");
  const pdf=name=>new File([bytes],name+".pdf",{type:"application/pdf"});
  const canvas=document.createElement("canvas");
  canvas.width=120;canvas.height=80;
  const png=await new Promise(done=>canvas.toBlob(done));
  const picture=i=>new File([png],"picture"+i+".png",{type:"image/png"});
  const drop=(node,list)=>{
    const dataTransfer=new DataTransfer();
    for(const file of list)dataTransfer.items.add(file);
    for(const type of ["dragover","drop"])node.dispatchEvent(new DragEvent(type,{dataTransfer,bubbles:true,cancelable:true}));
  };
  function verify(condition,label){
    if(!condition)root.dataset.step=label;
    check(condition,label);
  }
  function fit(label) {
    verify(root.scrollWidth<=root.clientWidth+1,label+"-document-width");
    for(const panel of all("#catalog,#filePanel,#optionsPanel,#settings,.optionGrid,#fileRows,.file,#sheets,#pagePlan,#imageBook,#result,#resultTools")){
      if(visible(panel))verify(panel.scrollWidth<=panel.clientWidth+1,label+"-overflow-"+(panel.id||panel.className));
    }
  }
  function reachable(node,label) {
    node.scrollIntoView({block:"center",inline:"nearest",behavior:"instant"});
    const r=node.getBoundingClientRect();
    const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
    verify(r.width>0&&r.height>0&&r.left>=-1&&r.right<=innerWidth+1&&node.contains(hit),
      label+"-covered-"+(node.id||node.parentElement.id||node.tagName)+"-by-"+(hit?.id||hit?.tagName));
  }
  function inspectButtons(selector,label) {
    for(const node of all(selector)){
      if(node.matches(":disabled")||!visible(node)||node.closest("[hidden],[inert]"))continue;
      if(node.tagName!=="SUMMARY"&&node.closest("details:not([open])"))continue;
      reachable(node,label);
    }
  }
  const back=()=>{
    const original=window.confirm;
    try{window.confirm=()=>true;$("#back").click()}finally{window.confirm=original}
    check(!$("#catalog").hidden,"back-home");
  };
  const change=(key,value)=>{
    const input=$("#option-"+key);
    input.value=value;
    for(const type of ["input","change"])input.dispatchEvent(new Event(type,{bubbles:true}));
  };
  const copy=()=>clickConfirmed("#applyToAll",english?"Replace these settings":"将覆盖其余");
  const waitForSources=label=>until(label,()=>!previewBusy&&!helperCount&&
    (action==="image-pdf"?!$("#run").disabled:isOfficeInput()||previewTotal===3&&
      (!liveTool()||$("#large").naturalWidth>0&&!/正在|Updating/.test($("#stageInfo").textContent))));
  const snapshot=()=>JSON.stringify([readForm(),...files.map(file=>options(file))]);
  const forced=matchMedia("(forced-colors: active)").matches;
  function contrast(label,foreground,background=foreground){
    if(forced)return; // Windows supplies the user's own text and surface colors.
    const luminance=rgb=>rgb.match(/\d+/g).slice(0,3).reduce((sum,value,i)=>{
      const x=Number(value)/255;
      return sum+[.2126,.7152,.0722][i]*(x<=.04045?x/12.92:((x+.055)/1.055)**2.4);
    },0);
    const a=luminance(getComputedStyle($(foreground)).color);
    const b=luminance(getComputedStyle($(background)).backgroundColor);
    verify((Math.max(a,b)+.05)/(Math.min(a,b)+.05)>=4.5,"contrast-"+label+"-"+root.dataset.theme);
  }
  function setTheme(mode){
    click("#themeToggle");
    inspectButtons("#themePicker button","theme-dialog");
    click("#theme-"+mode);
    check(!$("#themePicker").open&&localStorage.getItem("pdf.theme.v1")===mode,"save-theme-"+mode);
    const expected=mode==="system"?(matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light"):mode;
    check(root.dataset.theme===expected&&(forced||getComputedStyle(root).colorScheme===expected),"palette-"+mode);
    fit("theme-"+mode);
  }
  await until("components",()=>!!$("#readyTitle").textContent);
  check($("#recentTools").hidden,"empty-history");
  check(root.dataset.themeMode==="system"&&!localStorage.getItem("pdf.theme.v1"),"default-system-theme");
  inspectButtons("header button","header");
  $("#themeToggle").focus();await press("Enter","open-theme");
  check($("#themePicker").open&&focused($("#theme-system")),"theme-selected-focus");
  await press("Escape","close-theme");
  check(!$("#themePicker").open&&focused($("#themeToggle")),"theme-restored-focus");
  for(const theme of ["light","dark","system"]){
    setTheme(theme);
    contrast("catalog-drop","#catalogDrop");contrast("theme-control","#themeToggle");
    contrast("secondary-text","#subtitle","body");contrast("search","#search");
    contrast("tab",".tabs [aria-pressed=true]");
  }
  fit("catalog");
  inspectButtons("#catalog button","catalog");
  drop(document.body,[picture(1),picture(2)]);
  check(all(".tool.matched").length===1&&visible($("#quickTool")),"image-route");
  check(focused($("#quickTool")),"quick-tool-focus");
  await press("Enter","quick-tool");
  await waitForSources("image-route-loaded");
  check(action==="image-pdf"&&files.length===2,"quick-entry-files");
  const beforeTheme=snapshot();
  for(const theme of english?["light","dark"]:["dark","light"]){
    setTheme(theme);
    contrast("active-file",".file.active .scope",".file.active");
    contrast("parameters","#option-paper");
    contrast("process","#run");contrast("current-file","#currentFile","#optionsPanel");
    check(snapshot()===beforeTheme&&files.length===2,"theme-keeps-form");
  }
  back();
  drop($("#catalog"),[pdf("draft"),pdf("appendix")]);
  check(!$("#tool-organize")&&!!$("#tool-merge.matched")&&!$("#tool-word-pdf"),"compatible-count");
  drop($("#tool-rotate strong"),[pdf("replacement")]);
  await waitForSources("direct-drop");
  check(files.length===1&&files[0].name==="replacement.pdf","no-stale-selection");back();
  click("#recent-rotate");
  check(files.length===0,"recent-no-files");back();
  // Repeated switches should reuse only the same source File objects.
  const reads=()=>performance.getEntriesByType("resource").filter(x=>x.name.endsWith("/pdf-tools/preview")).length;
  const readStart=reads();
  click("#tool-rotate");drop($("#filePanel"),[pdf("a"),pdf("b")]);
  await waitForSources("two-pdfs");
  for(const i of [1,0,1,0]){
    click("#pick-"+i);await waitForSources("select-original-"+i);
    check(activeFile===files[i]&&previewTotal===3,"active-original");
  }
  check(reads()-readStart===2,"reuse-first-thumbnails");
  click("#reverseFiles");
  const originals=files.slice(),previous=activeFile;
  check(visible($("#switchTool"))&&!$("#switchTool option[value=organize]")&&$("#switchTool option[value=merge]"),"switch-targets");
  const confirmBefore=window.confirm;
  let asked=0;
  try{
    window.confirm=()=>++asked===2;
    select("#switchTool","merge");
    check(action==="rotate"&&$("#switchTool").value===""&&asked===1,"switch-declined");
    select("#switchTool","merge");
  }finally{window.confirm=confirmBefore}
  await waitForSources("switch-merge");
  check(asked===2&&action==="merge"&&activeFile===previous&&files.every((f,i)=>f===originals[i])&&!$("#run").disabled,"switch-originals");
  back();
  select("#globalBusiness","drawings");
  $("#tool-width").click();
  check($("#businessScope").value==="drawings"&&controls.width.value==="210","scene-selected");
  change("width","333");
  $("#businessPresets").open=true;
  select("#businessScope","expenses");
  check(controls.width.value==="333","scene-keeps-manual-setting");
  select("#businessScope","drawings");
  click("#sceneApply");
  check(controls.width.value==="420","apply-explicitly");back();
  select("#globalBusiness","");
  const ids=all(".tool").map(node=>node.id);
  check(ids.length===28,"all-tools");
  for(const id of ids){
    root.dataset.step=id;
    click("#"+id);
    const extension=$("#picker").accept.split(",")[0];
    const inputs=Array.from({length:action==="organize"?1:action==="insert"?3:2},(_,i)=>{
      if(action==="image-pdf")return picture(i);
      const name=i?"second"+i:"input-"+"a".repeat(64);
      return extension===".pdf"?pdf(name):new File([bytes],name+extension);
    });
    drop($("#filePanel"),inputs);
    await waitForSources(id+"-load");
    check(files.length===inputs.length,"input-count");
    if(isOfficeInput()&&parallelAvailable()){
      check(visible($("#officeBatch"))&&$("#parallelOffice").checked,"parallel-default");
      reachable($("#parallelOffice"),"parallel-option");
      change("officeEngine","simple");check($("#officeBatch").hidden,"serial-basic");
      change("officeEngine","auto");check(visible($("#officeBatch")),"parallel-auto");
    }else check($("#officeBatch").hidden,"parallel-unavailable");
    const required=["numbers","watermark","stamp","crop","pdf-word","pdf-ppt","pdf-excel","images","invoice","nup"];
    const advanced=all(".advancedOptions");
    if(required.includes(action))check(advanced.length>0,"missing-advanced");
    check(advanced.every(box=>!box.open),"initially-closed");
    if(controls.pages&&canChoose())change("pages","1");
    if(action==="insert"){
      $("#pick-1").click();await waitForSources("insert-source");
    }
    if(files.length>1){
      for(const key of individually())check($("#fileOptions").contains(controls[key]),"scope-"+key);
      if(individually().length)check(visible($("#fileOptionsTitle"))&&$("#fileOptionsTitle").textContent.includes(activeFile.name),"scope-name");
      if(!$("#sharedOptions").hidden)check(visible($("#sharedOptionsTitle")),"shared-title");
    }
    fit(id);
    inspectButtons("#work button,#work summary,#switchTool",id);
    const before=snapshot();
    for(const panel of advanced){
      const summary=panel.querySelector("summary");
      if(action==="numbers"){
        summary.focus();await press("Enter","advanced");
        check(panel.open&&focused(summary),"advanced-keyboard");
      }else summary.click();
    }
    verify(snapshot()===before,id+"-expanded-values");
    fit(id+"-open");
    inspectButtons("#settings input:not([type=file]),#settings select",id);
    if(action==="numbers"){
      change("marginLeft","11.25");
      check(!$(".advancedBadge").hidden,"changed-badge");
      $(".advancedOptions").open=false;
      controls.marginLeft.value="101";
      check(!$("#job").reportValidity()&&$(".advancedOptions").open&&document.activeElement===controls.marginLeft,"invalid-auto-open");
      change("marginLeft","11.25");
    }
    if(action==="watermark"){
      $("#businessApply").click();
      check(!$(".advancedBadge").hidden,"preset-badge");
    }
    if(action==="crop"){
      check(!$("#copyWarning").classList.contains("optionWarning"),"crop-default");
      controls.visibleOnly.click();
      check($("#copyWarning").classList.contains("optionWarning"),"raster-warning");
    }
    if(action==="rotate"){
      change("angle","270");
      check(options(files[1]).angle===90,"rotation-isolated");
      clickConfirmed("#copyRange",english?"Replace these settings":"将覆盖其余");
      check(options(files[1]).angle===90&&options(files[1]).pages==="1","range-only");
      copy();check(options(files[1]).angle===270,"copy-rotation");
    }
    if(action==="split"){
      change("splitMode","groups");change("groups","1,2-3");copy();
      check(options(files[1]).groups==="1,2-3"&&!Object.hasOwn(options(files[1]),"every"),"copy-split");
    }
    if(action==="blank"){
      change("count","3");change("blankPaper","a5");change("orientation","landscape");copy();
      const other=options(files[1]);
      check(other.count===3&&other.blankPaper==="a5"&&other.orientation==="landscape","copy-blank");
    }
    if(action==="width"){
      change("widthMode","page");change("basePage","2");copy();
      check(options(files[1]).basePage===2&&!Object.hasOwn(options(files[1]),"width"),"copy-width");
    }
    if(action==="tile"){
      stateFor(files[1]).geometry.edits[2]={cutsX:[.7],cutsY:[]};
      change("rows","3");change("cols","5");copy();
      const other=options(files[1]);
      check(other.rows===3&&other.cols===5&&other.pageEdits[2].cutsX[0]===.7,"copy-tile-keep-edits");
    }
    if(action==="stamp"){
      activeStamp.layout.set(files[1],{marks:{3:{size:44}}});
      change("pages","1");change("stampPages","2-3");copy();
      const other=options(files[1]);
      check(other.pages==="1"&&other.stamps[0].pages==="2-3"&&other.stamps[0].markEdits[3].size===44,"copy-stamp-keep-edits");
    }
    if(action==="insert"){
      change("after","2");change("insertPages","1");copy();
      check(options().insertPlan.every(item=>item.after===2&&item.pages==="1")&&stateFor(files[0]).fields.after==="1","source-only");
    }
    const adjusted=snapshot();
    for(const panel of advanced)panel.open=false;
    verify(snapshot()===adjusted,id+"-collapsed-values");
    for(const panel of all("#settings details"))panel.open=true;
    fit(id+"-all-options");
    inspectButtons("#settings button",id+"-all-options");
    if(action==="compress"){
      showResult(pdf("result-"+"a".repeat(80)));
      fit(id+"-result");
      inspectButtons("#result a,#result button,#result select",id+"-result");
      releaseOutput();
    }
    back();
  }
  const recent=JSON.parse(localStorage.getItem("pdf.recent.tools.v1"));
  check(recent.length===5&&recent.every(id=>ids.includes("tool-"+id))&&all("#recentItems button").length===5,"id-only-history");
  fit("recent");
  await pdfQueueLayout(bytes,english,inspectButtons);
  if(parallelAvailable()){
    root.dataset.step="parallel-office";
    click("#tool-word-pdf");
    drop($("#filePanel"),[1,2,3].map(i=>new File([bytes],"sample"+i+".docx")));
    await waitForSources("office-inputs");
    const original=host.request,requests=[];
    try{
      // Drive real controls with deferred local responses. Native rendering
      // and cleanup are covered separately by the offline executable tests.
      host.request=async(route,opts)=>{
        if(route==="/pdf-tools/progress")return Response.json({active:true,percent:25});
        check(route==="/pdf-tools/word-pdf","office-route");
        const id=opts.headers["X-PDF-Job"],name=opts.body.get("files").name.replace(".docx",".pdf");
        return new Promise(done=>requests.push({id,finish:()=>done(new Response(bytes,{headers:{
          "Content-Disposition":"attachment; filename*=UTF-8''"+name,"Content-Type":"application/pdf"
        }}))}));
      };
      click("#run");
      check(requests.length===2&&requests[0].id!==requests[1].id&&inFlight.size===2,"two-active");
      fit("parallel");
      click("#tasks");click("#toggleQueue");
      requests[1].finish();requests[0].finish();
      await until("office-paused",()=>!inFlight.size&&queuePaused);
      check(requests.length===2&&$("#foregroundProgress").value===66,"two-of-three");
      click("#toggleQueue");check(requests.length===3,"third-start");
      requests[2].finish();
      await until("office-ready",()=>!hasActiveJobs()&&!busy);
      check(jobs.map(j=>j.result.file.name).join(",")==="sample1.pdf,sample2.pdf,sample3.pdf","output-order");
      clickConfirmed("#clearTasks",english?"not been downloaded":"未下载");click("#dismiss");
    }finally{host.request=original}
    back();
  }
  root.dataset.smoke="ready";
}

// Reuse the real queue renderer, restoration path and Blob URLs. Do not
// actually download files or run conversions in the viewport suite.
async function pdfQueueLayout(bytes,english,inspectButtons){
  root.dataset.step="task-layout";
  const group={id:1,foreground:false};
  const session=await encodeSession([1,2].map(i=>({
    group,action:"stamp",source:"private.pdf",review:[[11,3,i],[10,0,1]],
    result:{file:new File([bytes],"out-"+i+"-"+"a".repeat(112)+".pdf")}
  })));
  await restoreSession(session);
  click("#tasks");
  const queue=$("#queue"),clear=$("#clearDownloaded");
  const fit=()=>{
    check(queue.scrollWidth<=queue.clientWidth+1,"queue-overflow");
    inspectButtons("#queue button,#queue a,#queue select,#queue summary,#queue input:not([type=file])","task-layout");
  };
  check(queue.open&&clear.disabled&&$("#capacityBar").value===bytes.length*2,"queue-capacity");
  check(innerWidth<1000||queue.getBoundingClientRect().width>=860,"queue-wide");
  $("#jobs .taskNotes details").open=true;
  fit();
  const keep=$("#task-2");
  $("#taskSearch").focus();
  $("#taskSearch").value="OUT-2";
  $("#taskSearch").dispatchEvent(new Event("input"));
  check(!$("#task-1")&&$("#task-2")===keep&&focused($("#taskSearch")),"task-search");
  click("#pickVisible");
  check($("#pickTask-2").checked&&$("#clearTasks").hidden,"task-filtered-pick");
  click("#resetTaskFilters");
  check($("#pickVisible").indeterminate&&!$("#pickTask-1").checked,"task-indeterminate");
  click("#pickTask-1");
  check($("#pickVisible").checked&&$("#continuePicked option[value=merge]")&&!$("#continuePicked option[value=organize]"),"task-choices");
  click("#taskPicked");
  check($("#taskFilter").value==="picked"&&visible($("#savePicked")),"task-selected-only");
  fit();
  click("#packPicked");
  check(visible($("#cancelPack"))&&!!$("#queue .zipProgress progress"),"zip-progress");
  fit();click("#cancelPack");
  await until("cancel-package",()=>!packing&&!$("#cancelPack"));
  check(clear.disabled&&$("#pickVisible").checked,"cancel-package-keeps-outputs");
  click("#clearPicked");
  // A fresh conversion can also provide transient OCR review coordinates.
  jobs[0].reference=new File([bytes],"original.pdf",{type:"application/pdf"});
  jobs[0].ocrBoxes=outputOcrBoxes(new Headers({"X-PDF-OCR-Boxes":"[[3,120,310,700,405]]"}));
  click("#pendingReview");fit();
  select("#reviewKind","11");click("#locate-1-11-3");
  const ready=()=>$("#reviewAdvance")&&!$("#reviewAdvance").disabled;
  await until("review-first",ready);
  const mark=$(".ocrOriginal i"),original=$(".ocrOriginal img").getBoundingClientRect();
  check(Math.abs(mark.getBoundingClientRect().left-original.left-original.width*.12)<2&&
    Math.abs(mark.getBoundingClientRect().top-original.top-original.height*.31)<2,"ocr-placement");
  click("#ocrToggle");check(!mark.getClientRects().length,"hide-ocr-marks");
  click("#ocrToggle");check(mark.getClientRects().length,"show-ocr-marks");
  check($("#reviewPrev").disabled&&$("#reviewPosition").textContent.includes("1 / 2"),"filtered-review-count");
  check($("#taskPreview").scrollWidth<=$("#taskPreview").clientWidth+1,"review-width");
  inspectButtons("#reviewSteps button","review-controls");
  click("#reviewNext");await until("review-next",ready);
  check($("#reviewNext").disabled&&$("#reviewPosition").textContent.startsWith("#2"),"review-next-job");
  click("#reviewPrev");await until("review-prev",ready);
  click("#reviewAdvance");await until("review-advanced",ready);
  check($("#reviewPosition").textContent.startsWith("#2")&&$("#reviewPosition").textContent.includes("1 / 1"),"advance-keeps-filter");
  click("#closeTaskPreview");await until("review-back",()=>!$("#taskPreview").open);
  click("#reviewedTasks");
  check($("#jobs").children.length===1,"task-check");
  const csv=await reviewCSV(reviewRows()).text();
  check(csv.startsWith(english?"Task,Category,Page,Count":"任务,类别,页号,数量")&&
    csv.includes("#1,")&&csv.includes("#2,")&&!csv.includes(".pdf"),"task-csv-anonymous");
  const updated=await encodeSession(jobs);
  click("#allTasks");
  $("#download-1").addEventListener("click",e=>e.preventDefault(),{once:true});
  click("#download-1");
  check(clear.disabled&&!$("#capacityHint").hidden&&hasUnsaved(),"keep-unsaved-reviews");
  select("#taskFilter","changed");
  check($("#task-1")&&!$("#task-2"),"task-unsaved-reviews");
  click("#resetTaskFilters");
  click("#reviewedTasks");click("#verify-1-11-3");click("#allTasks");
  check(!hasUnsaved()&&!clear.disabled,"undo-enables-cleanup");
  click("#clearDownloaded");
  check(!$("#task-1")&&$("#task-2")&&clear.disabled&&$("#capacityBar").value===bytes.length,"keep-undownloaded");
  click("#clearTasks");
  check($("#capacityBar").value===0,"queue-empty");
  await restoreSession(updated);drawTasks();
  click("#reviewedTasks");
  check($("#verify-3-11-3")&&!$("#verify-4-11-3"),"check-restored-by-task");
  click("#allTasks");click("#pickVisible");
  select("#continuePicked","merge");
  await until("reuse-outputs",()=>!previewBusy&&!helperCount&&!$("#run").disabled);
  check(!queue.open&&action==="merge"&&files.length===2&&files.every((f,i)=>f===jobs[i].result.file),"reuse-ordered-results");
  click("#back");click("#tasks");click("#clearPicked");click("#clearTasks");click("#dismiss");
  // Use a waiting queue without dispatching any conversions in layout tests.
  for(const n of [5,6,7])jobs.push({n,group,action:"rotate",tool:"PDF",source:"source"+n+".pdf",
    items:[],params:{},notes:[],state:"waiting"});
  click("#tasks");click("#toggleQueue");click("#nextJob-7");
  check(queuePaused&&nextWaiting()===jobs[2]&&$("#queueStatus").textContent.includes("#7"),"queue-paused-priority");
  fit();
  clickConfirmed("#cancelWaiting",english?"3 waiting":"等待的 3 项");
  check(!queuePaused&&$("#queueControls").hidden&&jobs.every(j=>j.state==="cancelled"),"cancel-all-waiting");
  click("#clearTasks");click("#dismiss");
}
