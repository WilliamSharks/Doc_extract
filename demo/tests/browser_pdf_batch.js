// Exercise both real file controls, keeping the JSON in the disposable browser.
async function pdfPresetBundle() {
  const keys=["rotate","watermark"].map(tool=>"pdf.business.v1."+tool+".procurement");
  const prior=keys.map(key=>localStorage.getItem(key));
  const native=HTMLAnchorElement.prototype.click,create=URL.createObjectURL;
  let blob;
  try {
    $("#tool-rotate").click();
    $("#option-angle").value="180";
    $("#option-pages").value="5-7";
    $("#businessSave").click();
    $("#back").click();
    $("#tool-watermark").click();
    $("#option-text").value="PRIVATE";
    $("#option-password").value="SECRET";
    $("#option-size").value="39";
    $("#businessSave").click();
    URL.createObjectURL=function(value){blob=value;return create.call(URL,value)};
    HTMLAnchorElement.prototype.click=function(){check(this.download.endsWith(".json"),"preset-filename")};
    $("#businessExportAll").click();
    const text=await blob.text();
    check(JSON.parse(text).presets.length===2&&!/PRIVATE|SECRET|5-7|"password"|"pages"|"text"/.test(text),"preset-privacy");
    for(const key of keys)localStorage.removeItem(key);
    $("#option-size").value="45";
    const dt=new DataTransfer();
    dt.items.add(new File([blob],"settings.json"));
    $("#businessBundleFile").files=dt.files;
    $("#businessBundleFile").dispatchEvent(new Event("change",{bubbles:true}));
    await until("import-presets",()=>keys.every(key=>localStorage.getItem(key)));
    check($("#option-size").value==="45"&&JSON.parse(localStorage.getItem(keys[0])).angle==="180","preset-nondestructive");
    $("#businessApply").click();
    check($("#option-size").value==="39"&&$("#option-text").value==="PRIVATE","preset-apply");
    $("#back").click();
  } finally {
    HTMLAnchorElement.prototype.click=native;URL.createObjectURL=create;
    keys.forEach((key,i)=>prior[i]===null?localStorage.removeItem(key):localStorage.setItem(key,prior[i]));
  }
}

async function pdfBatchSelection(bytes, second = bytes) {
  // The standalone flow has already downloaded its reference PDF. Inspect
  // download links here without requesting more browser download permissions.
  if (!$("#queue").open) $("#tasks").click();
  if (!$("#clearTasks").hidden) clickConfirmed("#clearTasks","未下载");
  $("#dismiss").click();
  if (!$("#work").hidden) clickConfirmed("#back","当前编辑");
  $("#tool-delete").click();
  const picks = () => [...document.querySelectorAll("#fileRows .filePick")];
  const checks = () => [...document.querySelectorAll("#sheets .tile input[type=checkbox]")];
  const hasSelection = pages => checks().length === 3 &&
    checks().every((box, i) => box.checked === pages.includes(i+1)) &&
    $("#option-pages").value === pages.join(",");
  function add(data, name) {
    const upload = new DataTransfer();
    upload.items.add(new File([data], name, {type: "application/pdf"}));
    $("#picker").files = upload.files;
    $("#picker").dispatchEvent(new Event("change", {bubbles:true}));
  }
  add(bytes, "A.pdf");
  await until("batch-a-ready", () => hasSelection([]));
  checks()[1].click();
  check(hasSelection([2]), "batch-a-selection");
  add(second, "B.pdf");
  await until("batch-a-preserved", () => picks().length === 2 && hasSelection([2]));
  picks()[1].click();
  await until("batch-b-independent", () => hasSelection([]));
  checks()[0].click();
  check(hasSelection([1]) && !$("#run").disabled, "batch-b-selection");
  $("#run").click();
  const downloads = () => [...document.querySelectorAll("#jobs a[download]")];
  await until("batch-independent-results", () => !$("#result").hidden && downloads().length === 2);
  check(!$("#queue").open && visible($("#batchDownload")) && !$("#batchDownload").disabled &&
    $("#batchSummary").textContent.includes("成功 2 / 2 · 失败 0"), "batch-inline-summary");
  check(visible($("#continueBatch"))&&$("#continueBatch option[value=merge]")&&
    !$("#continueBatch option[value=organize]"),"batch-inline-choices");
  click("#batchDetails");
  check($("#queue").open,"batch-details");
  const links = downloads();
  check(links[0].href !== links[1].href && links.every((link, i) =>
    link.href.startsWith("blob:") && link.download.startsWith(i ? "B" : "A") &&
    link.download.endsWith(".pdf")), "batch-output-links");
  check(!$("#jobs [id^='send-']") && !$("#pack-all").disabled, "batch-local-only");
  await pdfSessionRoundTrip();
  $("#clearTasks").click();
  check(downloads().length === 0, "batch-clear");
  $("#dismiss").click();
  // One out-of-range document should not require resubmitting the successful one.
  const range=$("#option-pages");
  range.value="4";range.dispatchEvent(new Event("input",{bubbles:true}));
  click("#run");
  await until("partial-ready",()=>!$("#result").hidden&&downloads().length===1&&$("#jobs [id^=editFailed-]"));
  click("#batchDetails");
  const first=downloads()[0].href;
  const failed=$("#jobs [id^=editFailed-]").id.split("-")[1];
  check(!$("#retry-"+failed),"no-retry-invalid-snapshot");
  click("#editFailed-"+failed);
  check(!$("#queue").open&&visible($("#retryCurrent"))&&$("#run").hidden&&range.value==="4","correct-file-only");
  click("#retryCurrent");
  check(!$("#queue").open&&visible($("#retryCurrent")),"reject-still-invalid");
  range.value="1";range.dispatchEvent(new Event("input",{bubbles:true}));
  click("#retryCurrent");
  await until("fixed-only",()=>$("#queue").open&&downloads().length===2&&$("#download-"+failed));
  check(downloads()[0].href===first&&!$("#editFailed-"+failed),"keep-first-output");
  clickConfirmed("#clearTasks","未下载");click("#dismiss");
}
