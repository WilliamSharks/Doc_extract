// Standalone local tool smoke. Use only the generated PDF, a synthetic stamp, and a disposable style slot.
async function pdfMarkLayout(bytes) {
  function input(node,value) {
    node.value=value;
    node.dispatchEvent(new Event("input",{bubbles:true}));
    node.dispatchEvent(new Event("change",{bubbles:true}));
  }
  function file(node,data,name,type) {
    const dt=new DataTransfer();
    dt.items.add(new File([data],name,{type}));
    node.files=dt.files;
    node.dispatchEvent(new Event("input",{bubbles:true}));
    node.dispatchEvent(new Event("change",{bubbles:true}));
  }
  async function open(name) {
    $("#tool-"+name).click();
    file($("#picker"),bytes,name+".pdf","application/pdf");
    await until("mark-open-"+name,()=>!$("#viewer").hidden && $("#large").naturalWidth>300 &&
      !$("#stageInfo").textContent.includes("正在"));
  }
  await open("stamp");
  check($("#stamp-0").textContent==="1 · 已审核","default-stamp-label");
  input($("#option-text"),"已审核可归档备用");
  check($("#stamp-0").textContent==="1 · 已审核可归档…"&&
    $("#stamp-0").getAttribute("aria-label").includes("已审核可归档备用"),"short-stamp-label");
  input($("#option-text"),"FIRST");
  $("#markSingle").click();
  $("#addStamp").click();
  check($("#stamp-1").getAttribute("aria-pressed")==="true"&&!$("#localMarkSize"),"stamp-local-scope");
  // Wait for the second stamp before changing its type. Otherwise the browser
  // can coalesce two previews while it is creating the image blob.
  await until("stamp-added-proof",()=>!$("#stageInfo").textContent.includes("正在"));
  const canvas=document.createElement("canvas");
  canvas.width=canvas.height=20;
  canvas.getContext("2d").fillRect(0,0,20,20);
  const blob=await new Promise(done=>canvas.toBlob(done));
  input($("#option-kind"),"image");
  file($("#option-asset"),blob,"finance-stamp-2026.png","image/png");
  check($("#stamp-1").textContent.includes("图片章 · finance-…6.png")&&
    $("#stamp-1").title.includes("finance-stamp-2026.png"),"short-stamp-filename");
  file($("#option-asset"),blob,"sample.png","image/png");
  const overlay=$("#overlay"),rect=overlay.getBoundingClientRect();
  for(const type of ["pointerdown","pointermove","pointerup"]) {
    overlay.dispatchEvent(new PointerEvent(type,{isPrimary:true,pointerId:19,bubbles:true,
      clientX:rect.left+rect.width*.5+2,clientY:rect.top+rect.height*.33}));
  }
  check(!!$(".snapLine.vertical")&&$(".pin").style.left==="50%","stamp-snapping");
  $("#stamp-0").click();
  check($("#option-text").value==="FIRST"&&!!$("#localMarkSize"),"stamp-restored");
  check($("#stamp-0").textContent==="1 · FIRST"&&$("#stamp-1").textContent==="2 · 图片章 · sample.png","stamp-stack-labels");
  $("#stamp-1").click();
  check($("#option-asset").files[0]?.name==="sample.png","stamp-asset-restored");
  await until("stamp-stack-proof",()=>!$("#stageInfo").textContent.includes("正在"));
  $("#run").click();
  await until("multi-stamp",()=>!$("#result").hidden);
  clickConfirmed("#back","当前编辑");
  await open("watermark");
  const storageKey="pdf.watermark.style.v1.5",prior=localStorage.getItem(storageKey);
  try {
    $("#watermarkSlot").value="5";
    input($("#option-text"),"DO_NOT_SAVE");
    input($("#option-evenPosition"),"bl");
    $("#option-tile").click();
    input($("#option-tileGapX"),"22.5");
    input($("#option-tileGapY"),"8");
    $("#watermarkSave").click();
    const saved=JSON.parse(localStorage.getItem(storageKey));
    check(saved.tileGapX==="22.5"&&saved.tileGapY==="8"&&!Object.hasOwn(saved,"text")&&
      !Object.hasOwn(saved,"asset")&&!Object.hasOwn(saved,"password"),"watermark-style-only");
    input($("#option-tileGapX"),"33");
    $("#watermarkApply").click();
    check($("#option-tileGapX").value==="22.5"&&$("#option-text").value==="DO_NOT_SAVE","restore-watermark");
    $("#option-tile").click();
    check(!$("#option-evenPosition").disabled&&$("#option-evenPosition").value==="bl","watermark-even");
    $("#watermarkDelete").click();
    check(!localStorage.getItem(storageKey),"delete-watermark");
  } finally {
    if(prior===null)localStorage.removeItem(storageKey);else localStorage.setItem(storageKey,prior);
  }
  clickConfirmed("#back","当前编辑");
  await open("numbers");
  // The contact sheet below has its own previews. Close the live single-page
  // editor so its debounced request cannot race the two contact sheet requests.
  $("#hide").click();
  input($("#option-numberLayout"),"duplex");
  $("#numberProof").click();
  await until("number-contact-sheet",()=>document.querySelectorAll("#proofPanel .proofs img").length===3);
  check($("#proofPanel").textContent.includes("1 / 3")&&$("#proofPanel").textContent.includes("3 / 3"),"number-total");
  input($("#option-pages"),"3,1");
  $("#numberProof").click();
  await until("number-custom-order",()=>document.querySelectorAll("#proofPanel .proofs img").length===2);
  check($("#proofPanel figcaption").textContent.includes("原第 3 页")&&
    $("#proofPanel figcaption").textContent.includes("1 / 3"),"number-full-document-count");
  clickConfirmed("#back","当前编辑");
  $("#tasks").click();
  const original=window.confirm;
  try{window.confirm=()=>true;$("#clearTasks").click()}finally{window.confirm=original}
  $("#dismiss").click();
}

async function pdfOcrGuide(bytes) {
  $("#tool-pdf-word").click();
  const files=new DataTransfer();
  files.items.add(new File([bytes],"ocr.pdf",{type:"application/pdf"}));
  $("#picker").files=files.files;
  $("#picker").dispatchEvent(new Event("change"));
  const guide=$("#ocrGuide"),ocr=$("#option-ocr"),mode=$("#option-conversionMode");
  await until("ocr-thumbnails",()=>document.querySelectorAll("#sheets .tile").length===3&&
    $("#preflight").textContent.includes("页可能需要识别"));
  const page=$('#sheets [data-page="2"] .paper');
  check(!guide.hidden&&guide.textContent.includes("OCR")&&page.getAttribute("aria-describedby")==="ocrGuide","ocr-guide");
  ocr.click();
  check(guide.hidden&&!page.hasAttribute("aria-describedby"),"ocr-guide-off");
  ocr.click();
  mode.value="layout";mode.dispatchEvent(new Event("change",{bubbles:true}));
  check(guide.hidden&&ocr.disabled,"ocr-guide-layout");
  mode.value="editable";mode.dispatchEvent(new Event("change",{bubbles:true}));
  check(!guide.hidden&&!ocr.disabled,"ocr-guide-editable");
  page.focus();
  page.dispatchEvent(new KeyboardEvent("keydown",{key:"Enter",bubbles:true,cancelable:true}));
  await until("ocr-detail",()=>!$("#viewer").hidden&&$("#large").naturalWidth>300&&
    $("#stageInfo").textContent.includes("框选"));
  const overlay=$("#overlay"),r=overlay.getBoundingClientRect();
  for(const [type,p] of [["pointerdown",.2],["pointermove",.7],["pointerup",.7]]){
    overlay.dispatchEvent(new PointerEvent(type,{isPrimary:true,pointerId:24,bubbles:true,
      clientX:r.left+r.width*p,clientY:r.top+r.height*p}));
  }
  check(document.querySelectorAll(".ocrBadge").length===1&&page.parentElement.querySelector(".ocrBadge")?.textContent==="已框选 OCR"&&
    page.getAttribute("aria-label").includes("已框选 OCR"),"ocr-marked-page");
  check(!$("#ocrOnly").checked&&!options().ocrOnlyPages,"supplement-by-default");
  $("#ocrOnly").click();
  check(options().ocrOnlyPages?.join()==="2"&&$(".ocrBadge").textContent==="只识别框内"&&
    page.getAttribute("aria-label").includes("只识别框内"),"region-only");
  ocr.click();check(!$(".ocrBadge")&&guide.hidden&&!options().ocrOnlyPages&&!options().ocrRegions,"ocr-badge-hidden");
  ocr.click();check(!!$(".ocrBadge")&&!guide.hidden&&$("#ocrOnly").checked,"ocr-badge-restored");
  $("#clearRegion").click();
  check(!$(".ocrBadge")&&!$("#ocrOnly")&&!options().ocrOnlyPages&&!page.getAttribute("aria-label").includes("OCR"),"ocr-region-cleared");
  $("#hide").click();
  clickConfirmed("#back","当前编辑");
}
