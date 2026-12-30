async function pdfSessionRoundTrip() {
  const pending=()=>!window.dispatchEvent(new Event("beforeunload",{cancelable:true}));
  check(pending(),"missing-unload-guard");
  const native=HTMLAnchorElement.prototype.click,create=URL.createObjectURL;
  let snapshot,blob;
  try {
    URL.createObjectURL=function(value){blob=value;return create.call(URL,value)};
    HTMLAnchorElement.prototype.click=function(){
      if(this.download.endsWith(".pdftasks"))snapshot=this.href;
      else native.call(this);
    };
    $("#saveSnapshot").click();
    await until("save-snapshot",()=>snapshot&&!$("#loadSnapshot").disabled);
  } finally {HTMLAnchorElement.prototype.click=native;URL.createObjectURL=create}
  check(!pending(),"downloaded-unload");
  check(blob?.size>12,"snapshot-bytes");
  $("#clearTasks").click();
  check(!$("#jobs a[download]"),"clear-after-save");
  const dt=new DataTransfer();
  dt.items.add(new File([blob],"test.pdftasks"));
  $("#snapshotFile").files=dt.files;
  $("#snapshotFile").dispatchEvent(new Event("change"));
  await until("restore-snapshot",()=>document.querySelectorAll("#jobs a[download]").length===2);
  check(!pending()&&$("#jobs").textContent.includes("本地会话恢复"),"restored-local-outputs");
}

async function pdfCompression(bytes) {
  $("#tool-compress").click();
  const dt=new DataTransfer();
  dt.items.add(new File([bytes],"check.pdf",{type:"application/pdf"}));
  $("#picker").files=dt.files;$("#picker").dispatchEvent(new Event("change"));
  await until("compress-upload",()=>!$("#run").disabled);
  $("#run").click();
  await until("compress-output",()=>!$("#result").hidden);
  check($("#outputNotes").textContent.includes("减小"),"compression-explained");
  $("#compareCompression").click();
  const pair=()=>[...document.querySelectorAll(".comparePair img")];
  await until("compression-pair",()=>pair().length===2&&pair().every(img=>img.naturalHeight>300));
  const first=pair()[0];$("#zoom-4").click();
  await until("compression-zoom",()=>pair().length===2&&pair()[0]!==first&&pair()[0].naturalHeight>300);
  check(pair().every(img=>img.src.startsWith("data:image/png")),"lossless-comparison");
  $("#compareNext").click();
  await until("compression-page",()=>pair()[0]?.alt.endsWith("2"));
  $("#closeTaskPreview").click();
  const nextSource=$("#download").download;
  check($("#continue-merge")&&$("#continue-stamp")&&$("#continue-pdf-image")&&
    $("#continueMore option[value=watermark]"),"recommended-next");
  click("#continue-merge");
  await until("chain",()=>document.querySelectorAll("#sheets img").length===3&&!previewBusy);
  check(action==="merge"&&files[0].name===nextSource&&$("#jobs a[download]")&&!$("#queue").open,"chain-result");
  $("#back").click();$("#tasks").click();clickConfirmed("#clearTasks","未下载");$("#dismiss").click();
}
