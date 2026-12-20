// Inserted into the isolated browser_flow.js closure for the Excel template case.
async function templateFlow(bytes) {
  function attach(selector, content, name) {
    const files = new DataTransfer();
    files.items.add(new File([content], name, {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
    const input = $(selector);
    input.files = files.files;
    input.dispatchEvent(new Event("change", {bubbles:true}));
  }
  attach("#sourceInputPro", bytes, "Ledger.xlsx");
  click("#sourceFileListPro [data-load-sheets]");
  const source = "#sourceFileListPro [data-source-sheet]";
  await until("source-sheets", () => visible($(source)));
  select(source, "0");
  check($(source).selectedOptions[0].text === "Ledger", "source-selected");

  const template = Uint8Array.from(atob("__TEMPLATE__"), ch => ch.charCodeAt(0));
  attach("#styleInputPro", template, "填充样表 #1.xlsx");
  const sheet = $("#parseSheetPro");
  await until("template-sheets", () => visible(sheet) && !sheet.disabled);
  check(sheet.options.length === 2 && sheet.selectedOptions[0].text === "Summary", "template-default");
  select("#parseSheetPro", "1");
  check(sheet.selectedOptions[0].text === "Data", "template-selected");
  click("#startBtn");

  await waitForParse("template-parse");

  const buyer = '#mappingRows select[data-map-index="2"]';
  const status = () => [...document.querySelectorAll("#mappingRows .mapping-tag")].map(tag => tag.textContent).join("|");
  async function preview(name, phase) {
    await until("preview-" + phase + "-" + name, () => {
      check(!visible($("#mappingRetry")), "preview-error-" + phase);
      const first = $('#mappingRows select[data-map-index="0"]');
      return visible($("#mappingEditor")) && visible(first) && !first.disabled && !$("#mappingSheet").disabled &&
        $("#mappingSheet").selectedOptions[0]?.text === name;
    });
    if (name !== "Data") return;
    const targets = [...document.querySelectorAll("#mappingRows td:nth-child(2)")].map(cell => cell.textContent);
    check(targets.join("|") === "ID|Amount|Buyer" && status() === "Exact|Exact|Unmatched" &&
      $(buyer).value === "auto" && $("#mappingSave").disabled, "template-auto");
  }
  await preview("Data", "initial");
  check($("#mappingReuse").disabled && $("#mappingFile").textContent === "填充样表 #1.xlsx", "template-new");
  click("#mappingReviewOnly");
  check(status() === "Unmatched" && visible($(buyer)), "template-filter");
  click("#mappingReviewOnly");

  // Reusing ID would collide with an automatic match. The user must fix it before saving.
  const choice = name => [...$(buyer).options].find(option => option.text === name).value;
  select(buyer, choice("ID"));
  check(status() === "Source conflict|Exact|Source conflict" && $("#mappingSave").disabled &&
    $("#mappingDownload").disabled, "template-conflict");
  select(buyer, choice("Client"));
  check(status() === "Exact|Exact|Manual" && !$("#mappingDownload").disabled, "template-corrected");

  const name = "采购核对 · Buyer";
  click("#mappingRuleName");
  check(document.execCommand("insertText", false, name) && $("#mappingRuleName").value === name, "template-rule-name");
  click("#mappingSave");
  const rules = JSON.parse(localStorage.getItem("a23.template-rules.v1"));
  check(rules.length === 1 && rules[0].name === name &&
    rules[0].schema === JSON.stringify(["xlsx", ["Amount", "Buyer", "ID"]]) &&
    JSON.stringify(rules[0].choices) === JSON.stringify([["Buyer", "Client"]]), "template-rule-saved");

  // Recreate the mapping from fresh previews so the original manual override cannot carry over.
  select("#mappingSheet", "0");
  await preview("Summary", "switch");
  check($("#mappingReuse").disabled && !$(buyer) && !$("#mappingRuleName").value, "template-rule-scope");
  select("#mappingSheet", "1");
  await preview("Data", "reuse");
  check($("#mappingRules").selectedOptions[0].text === name && !$("#mappingReuse").disabled, "template-rule-found");
  click("#mappingReuse");
  check($(buyer).selectedOptions[0].text === "Client" && status() === "Exact|Exact|Manual" &&
    $("#mappingMessage").textContent === "Local rule applied. Review before filling.", "template-rule-applied");
  click("#mappingDownload");
  await waitDownload("xlsx");
  check(!root.dataset.failure, "template-download");
  root.dataset.smoke = "ready";
}
