// Browser smoke for the real toolbar, page renderer, downloaded PDF and extraction handoff.
async function pdfToolsFlow(bytes, standalone=false, setup=false) {
  const frame = () => standalone ? document : $("#pdfToolboxDialog iframe")?.contentDocument;
  const find = selector => frame()?.querySelector(selector);
  const escape = () => frame().defaultView.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",cancelable:true}));
  const workspaceState = () => [$("#sourceFileListPro").textContent, $("#styleFileListPro").textContent,
    $("#promptInputPro").value, $("#modelSelect").value, $("#proModeBtn").getAttribute("aria-pressed"),
    localStorage.getItem("a23.llm.gateway.config"), sessionStorage.getItem("a23.batch.resume.v1")];
  let original;
  if (setup) {
    await until("setup", () => $("#a23AccessToken:disabled") && $("#llmGatewayStatus.ok") &&
      visible($("#pdfToolboxSetup")) && document.body.classList.contains("llm-gateway-active"));
    $("#llmGatewayModel").value = "unsaved-model";
    $("#llmGatewayModel").dispatchEvent(new Event("input", {bubbles:true}));
    click("#pdfToolboxSetup");
  } else if (!standalone) {
    const template = Uint8Array.from(atob("__PDF_TEMPLATE__"), ch => ch.charCodeAt(0));
    for (const [selector, name, data] of [["#sourceInputPro","original.pdf",bytes],["#styleInputPro","template.docx",template]]) {
      const selection = new DataTransfer();
      selection.items.add(new File([data], name));
      $(selector).files = selection.files;
      $(selector).dispatchEvent(new Event("change", {bubbles:true}));
    }
    $("#promptInputPro").value = "Keep this extraction prompt";
    $("#promptInputPro").dispatchEvent(new Event("input", {bubbles:true}));
    original = workspaceState();
    check(original[0].includes("original.pdf") && original[1].includes("template.docx"), "pending-inputs");
    location.hash = "pdf-tools";
    await until("direct-entry", () => find("#tool-organize"));
    const first = frame();
    find("#close").click();
    await until("return-to-extraction", () => !location.hash && !$("#pdfToolboxDialog").open);
    check(JSON.stringify(workspaceState()) === JSON.stringify(original), "unchanged-on-close");
    click("#pdfToolboxOpen");
    check(frame()===first,"same-frame-on-reopen");
  }
  await until("toolbox", () => find("#tool-organize"));
  if(!standalone){
    const child=frame().documentElement,host=document.documentElement,initial=host.style.colorScheme;
    check(child.dataset.themeMode==="app"&&child.dataset.theme===getComputedStyle(document.body).colorScheme,
      "theme-follows-workspace");
    try{
      host.style.colorScheme="light";
      await until("light-workspace",()=>child.dataset.theme==="light");
      find("#themeToggle").click();find("#theme-light").click();
      host.style.colorScheme="dark";
      await sleep(0);
      check(child.dataset.theme==="light"&&localStorage.getItem("pdf.theme.v1")==="light","explicit-frame-theme");
      find("#themeToggle").click();find("#theme-app").click();
      check(child.dataset.theme==="dark"&&localStorage.getItem("pdf.theme.v1")===null,"restore-workspace-theme");
    }finally{host.style.colorScheme=initial}
  }
  const items = [...frame().querySelectorAll(".tool")];
  check(items.length === 28, "catalog");
  if(standalone)escape(); // The smoke harness rejects unexpected exit confirmations.
  for (const item of items) {
    item.click();
    check(!find("#work").hidden && find("#run").disabled && find("#picker").accept &&
      find("#workTitle h1").textContent === item.querySelector("strong").textContent, "open-" + item.id);
    find("#back").click();
  }
  if(standalone)await pdfPresetBundle();
  find("#tool-organize").click();
  const uploads = new DataTransfer();
  uploads.items.add(new File([bytes], "pages.pdf", {type: "application/pdf"}));
  find("#picker").files = uploads.files;
  find("#picker").dispatchEvent(new Event("change"));
  const shown = () => [...frame().querySelectorAll("#sheets img")];
  await until("three-pages", () => shown().length === 3 && !find("#run").disabled);
  find("#select-odd").click();
  find("#batchRotate").click();
  check(shown()[2].style.transform.includes("90deg") && shown()[1].style.transform.includes("0deg"), "batch-rotate");
  find("#reversePages").click();
  check(shown()[0].alt.includes("3"), "page-reverse");
  if(standalone){
    const shortcut=(key,opts={})=>!window.dispatchEvent(new KeyboardEvent("keydown",{key,ctrlKey:true,cancelable:true,...opts}));
    check(!shortcut("z",{isComposing:true})&&shown()[0].alt.includes("3"),"skip-ime-undo");
    check(shortcut("z")&&shown()[0].alt.includes("1"),"undo-page-order");
    check(shortcut("y")&&shown()[0].alt.includes("3"),"redo-page-order");
  }
  find("#undoPages").click();find("#undoPages").click();
  check(shown()[0].alt.includes("1") && !shown()[0].style.transform.includes("90deg"), "page-undo");
  const button = (page, action) => find(".tile:nth-child(" + page + ") button:nth-child(" + action + ")");
  button(1, 2).click(); // Rotate page 1.
  button(2, 3).click(); // Remove page 2.
  button(2, 1).click(); // Move page 3 before page 1.
  if (standalone) {
    find(".tile .paper").click();
    await until("ordered-view",()=>find("#large").naturalWidth>300&&find("#large").alt.includes("3"));
    find("#nav input").focus();
    check(window.dispatchEvent(new KeyboardEvent("keydown",{key:"ArrowRight",cancelable:true})),"numeric-input-keeps-keys");
    find("#next").focus();
    await press("ArrowRight","next-by-key");
    await until("ordered-last",()=>find("#large").naturalWidth>300&&find("#next").disabled&&find("#large").alt.includes("1"));
    check(find("#large").style.transform.includes("90deg"),"ordered-rotation");
    escape();escape();
    check(find("#viewer").hidden&&!find("#work").hidden&&shown().length===2,"escape-keeps-edits");
    const originalConfirm=window.confirm,prompts=[];
    try {
      window.confirm=message=>{prompts.push(message);return false};
      find("#clear").click();find("#back").click();
    } finally {window.confirm=originalConfirm}
    check(prompts.length===2&&prompts.every(text=>text.includes("当前编辑"))&&
      !find("#work").hidden&&shown().length===2&&shown()[1].style.transform.includes("90deg"),"decline-discard");
  }
  find("#run").click();
  check(!find("#foreground").hidden&&find("#foregroundName").textContent.includes("pages.pdf")&&
    !find("#cancelForeground").matches(":disabled")&&!find("#toBackground").matches(":disabled")&&
    find("#fields").disabled&&find("#foregroundProgress").max===100,"live-foreground-controls");
  if(!standalone){
    const current=frame();
    $("#pdfToolboxDialog").close();
    await until("hidden-result",()=>!find("#result").hidden);
    click(setup?"#pdfToolboxSetup":"#pdfToolboxOpen");
    check(frame()===current&&!!find("#download-1")&&!find("#result").hidden,"completed-while-hidden");
  }
  await until("ready", () => !find("#result").hidden);
  find("#checkOutput").click();
  await until("output-preview", () => shown().length === 2 && !find(".tile button"));
  find("#checkOutput").click();
  check(shown().length === 2 && shown()[1].style.transform.includes("90deg"), "preserve-edits");
  find("#download").click();
  check((await fetch("/_smoke/download/pdf", {cache:"no-store"})).ok, "pdf-download");
  if (standalone) {
    check(find("#send").hidden && find("#subtitle").textContent.includes("无需联网"), "offline");
    async function openEditor(name) {
      clickConfirmed("#back","当前编辑");find("#tool-" + name).click();
      const fresh = new DataTransfer();
      fresh.items.add(new File([bytes], name+".pdf",{type:"application/pdf"}));
      find("#picker").files = fresh.files;
      find("#picker").dispatchEvent(new Event("change"));
      await until(name+"-proof", () => shown().length === 3 && !find("#viewer").hidden &&
        find("#large").naturalWidth > 300 && !find("#stageInfo").textContent.includes("正在"));
    }
    const drag = (target,x,y,u,v,cancel=false) => {
      const rect=find("#overlay").getBoundingClientRect();
      for (const [event,node,a,b] of [["pointerdown",target,x,y],["pointermove",find("#overlay"),u,v],["pointerup",find("#overlay"),u,v]]) {
        if(cancel&&event==="pointerup")escape();
        node.dispatchEvent(new PointerEvent(event,{isPrimary:true,pointerId:7,bubbles:true,
          clientX:rect.left+rect.width*a,clientY:rect.top+rect.height*b}));
      }
    };
    await openEditor("crop");
    const fullWidth=find("#option-cropWidth").value;
    drag(find("#overlay"),.2,.1,.6,.8,true);
    check(!find("#viewer").hidden&&find("#option-cropWidth").value===fullWidth,"escape-cancels-drag");
    drag(find("#overlay"),.1,.1,.8,.9);
    check(Math.abs(+find("#option-cropWidth").value-98.8)<1, "draw-crop");
    find("#syncRange").value="3";find("#copyPages").click();
    check(find("#editTools small").textContent.includes("2"),"partial-copy");
    find("#sync").click();
    find("#run").click();find("#toBackground").click();
    check(find("#foreground").hidden&&!find("#fields").disabled&&!find("#back").disabled,"foreground-detached");
    find("#enqueue").click();
    find("#run").click();find("#tasks").click();
    click("#toggleQueue");click("#nextJob-4");
    await until("paused-after-current",()=>find("#download-2")&&find("#queueStatus").textContent.includes("#4"));
    check(find("#cancel-3")&&find("#cancel-4")&&!find("#download-3")&&!find("#download-4"),"hold-waiting-tasks");
    click("#nextJob-4");click("#dismiss");
    check(visible(find("#resumeForeground")),"resume-available");
    find("#cancelForeground").click();
    check(find("#foreground").hidden&&!find("#fields").disabled&&!find("#queue").open,"cancel-waiting-inline");
    find("#tasks").click();find("#cancel-3").click();
    check(!!find("#retry-3"),"cancel-queued");
    find("#retry-3").click();
    await until("queued-outputs",()=>frame().querySelectorAll("#jobs a[download]").length===3);
    clickConfirmed("#clearTasks","未下载");find("#dismiss").click();
    await openEditor("tile");
    drag(find(".cutLine.x"),.5,.2,.32,.2);
    check(find(".cutLine.x").dataset.value==="32.0%","drag-cut");
    find("#add-cutsY").click();find("#sync").click();
    check(frame().querySelectorAll(".cutLine.y").length===2,"add-cut");
    find("#run").click();
    await until("tile-export",()=>!find("#result").hidden);
    await openEditor("stamp");
    const previous=find("#large").src;
    drag(find("#overlay"),.8,.8,.2,.25);
    await until("stamp-moved",()=>find("#large").src!==previous && !find(".pin"));
    check(!!find("#preset"),"stamp-override");
    find("#run").click();
    await until("stamp-export",()=>!find("#result").hidden);
    const decodeFile = s => Uint8Array.from(atob(s), c=>c.charCodeAt(0));
    await pdfBatchSelection(decodeFile("__BATCH_A__"), decodeFile("__BATCH_B__"));
    find("#option-pages").value="1、3";
    find("#option-pages").dispatchEvent(new Event("input",{bubbles:true}));
    check(frame().querySelectorAll(".tile.chosen").length===2,"range-separators");
    find("#select-none").click();
    check(find("#run").disabled,"empty-not-all");
    clickConfirmed("#back","当前编辑");find("#tool-rotate").click();
    const rotateFile=new DataTransfer();
    rotateFile.items.add(new File([bytes],"rotate.pdf"));
    find("#picker").files=rotateFile.files;
    find("#picker").dispatchEvent(new Event("change"));
    await until("rotate-all",()=>shown().length===3&&frame().querySelectorAll(".tile.chosen").length===3);
    find("#select-none").click();
    check(find("#run").disabled&&!find("#option-allPages").checked,"rotate-none");
    find("#option-pages").value="1–2";
    find("#option-pages").dispatchEvent(new Event("input",{bubbles:true}));
    check(!find("#run").disabled && frame().querySelectorAll(".tile.chosen").length===2,"rotate-range");
    clickConfirmed("#clear","当前编辑");
    check(!shown().length&&find("#run").disabled,"clear-with-consent");
    $("#back").click();
    await pdfCompression(bytes);
    await pdfImageLayout();
    await pdfMarkLayout(bytes);
    await pdfOcrGuide(bytes);
    await pdfPageLayout(bytes);
    clickConfirmed("#close", "退出后本机服务将停止");
    await until("exit", () => document.body.textContent.includes("工具箱已退出"));
  } else if (setup) {
    check(find("#send").hidden, "no-handoff-before-setup");
    find("#close").click();
    await until("return-to-setup", () => !$("#pdfToolboxDialog").open && !!frame() && visible($("#pdfToolboxSetup")));
    check(document.body.classList.contains("llm-gateway-active") &&
      $("#llmGatewayModel").value === "unsaved-model", "model-draft");
  } else {
    check(JSON.stringify(workspaceState()) === JSON.stringify(original), "no-automatic-handoff");
    const current=frame(),url=find("#download").href;
    find("#send").click();
    const after = workspaceState();
    check(!$("#pdfToolboxDialog").open && after[0].includes("pages-") && after[0].includes("original.pdf") &&
      JSON.stringify(after.slice(1)) === JSON.stringify(original.slice(1)), "append-only-handoff");
    click("#pdfToolboxOpen");
    check(frame()===current&&find("#download").href===url&&!!find("#download-1")&&shown().length===2,
      "handoff-preserves-results");
    let prompts=0;
    current.defaultView.confirm=()=>++prompts===2;
    find("#exitToolbox").click();
    check(frame()===current&&$("#pdfToolboxDialog").open,"exit-declined");
    find("#exitToolbox").click();
    check(prompts===2&&!frame()&&!$("#pdfToolboxDialog").open,"explicit-exit");
  }
  root.dataset.smoke = "ready";
}
