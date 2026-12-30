// Exercise the six page-planning tools using only local previews.
async function pdfPageLayout(bytes) {
  const all = selector => [...document.querySelectorAll(selector)];
  const plan = () => $("#pagePlan").textContent;
  async function load(tool, pair=false) {
    if (!$("#work").hidden) clickConfirmed("#back","当前编辑");
    $("#tool-"+tool).click();
    const data = new DataTransfer();
    for (const name of pair ? ["A.pdf", "B.pdf"] : ["A.pdf"])
      data.items.add(new File([bytes], name, {type:"application/pdf"}));
    $("#picker").files = data.files;
    $("#picker").dispatchEvent(new Event("change"));
    await until(tool+"-source-pages", () => all("#sheets .tile").length === 3);
  }
  function set(key, value) {
    const input = $("#option-"+key);
    input.value = value;
    for (const event of ["input","change"]) input.dispatchEvent(new Event(event,{bubbles:true}));
  }
  async function proof(count) {
    $("#layoutProof").click();
    await until("layout-sheets-"+count, () => {
      const imgs = all("#proofPanel .sheetZoom img");
      return imgs.length===count && imgs.every(img=>img.naturalHeight>0);
    });
  }
  await load("merge", true);
  await until("merged-locations", () => plan().includes("6") && all(".file .scope")[1].textContent.includes("4–6"));
  $("#reverseFiles").click();
  check($(".file b").textContent==="B.pdf" && $(".file .scope").textContent.includes("1–3"),"merge-reorder");
  await load("split");
  set("every","2");
  check(all("#pagePlan .outputRow").length===2 && all("#sheets .tile.grouped").length===3,"split-count");
  check(/拆分-PDF-2份-\d{8}-\d{4}\.zip/.test(plan()),"split-archive-name");
  $("#break-1").click();
  check($("#option-groups").value==="1,2-3" && plan().includes("2–3"),"manual-split");
  set("groups","2-3，1-2");
  check(all("#sheets .tile")[1].querySelectorAll(".partNumber").length===2,"overlap-colors");
  await load("extract");
  set("pages","3,1-2");
  check(plan().includes("3 → 1–2") && plan().includes("A-提取页面.pdf"),"extract-order");
  $("#option-separate").click();
  check(all("#pagePlan .outputRow").length===3 && plan().includes("A-提取_0001_第3页.pdf"),"extract-file-names");
  await load("blank");
  set("blankPaper","next");
  check(plan().includes("原第 2 页"),"blank-next");
  set("blankPaper","a4");set("orientation","landscape");
  check(plan().includes("297 × 210 mm"),"blank-target-size");
  await load("nup");
  set("layout","long-h");
  await proof(1);
  check($("#proofPanel").textContent.includes("长页整体缩放"),"long-page-scale");
  await load("invoice",true);
  await until("invoice-files", () => plan().includes("3 张"));
  check(all("#invoicePresets button").length===12,"invoice-all-presets");
  $("#preset-2-2-landscape").click();
  check(plan().includes("A4 横向") && plan().includes("空 2 格"),"invoice-last-empty");
  await proof(2);
  check($("#proofPanel").textContent.includes("已添加裁切虚线"),"invoice-cut-lines");
  clickConfirmed("#back","当前编辑");
}
