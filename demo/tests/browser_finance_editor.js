// The last refund initially consumes C and B. Reassign it to A and B through
// the dialog and verify both receipt balances and the downstream FIFO links.
const editorCase = JSON.parse(atob("__TARGETED__"));
const editorSet = {version:1, name:"Refund editor", rules:[editorCase.rule]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[editorSet], active:editorSet}));

async function financeEditorFlow() {
  const grid = $("#financeAuditScroll"), dialog = $("#refundEditor");
  const opener = '#financeAuditScroll button[data-refund-edit="6"]';
  const cell = () => $('#docEditor tbody tr[data-qorigin="6"]').cells[editorCase.columns.indexOf(editorCase.rule.refund_ref)];
  const choice = (kind, row) => $('#refundChoices [data-refund-' + kind + '="' + row + '"]');
  const left = row => choice("left", row).textContent;
  const difference = () => $("#refundDifference").textContent;
  const apply = $("#refundApply"), cancel = $("#refundCancel");
  const reference = "=A-01:15.25, B-02:25";
  async function open(zh) {
    const button = $(opener);
    check(button.textContent.includes(zh ? "编辑拆分" : "Edit split"), "split-action");
    click(opener);
    await until("split-load", () => visible(dialog) && !apply.disabled && visible(choice("input", 3)));
    const title = document.getElementById(dialog.getAttribute("aria-labelledby"));
    check(dialog.matches(":modal") && dialog.getAttribute("role") === "dialog" && dialog.getAttribute("aria-modal") === "true" &&
      title?.textContent.trim() && focused(cancel), "split-dialog");
    check($("#refundMessage").getAttribute("aria-live") === "polite" &&
      $("#refundDifference").closest('[role=status][aria-live=polite]') &&
      $("#refundChoices").getAttribute("aria-label") === (zh ? "可用原付款" : "Eligible payments"), "split-aria");
    check($("#refundContext").textContent.includes("CNY") && $("#refundContext").textContent.includes("40.25") &&
      ["=A-01","B-02","C-03"].every(id => $("#refundChoices").textContent.includes(id)), "split-context");
    const rows = $("#refundChoices").querySelectorAll("[data-refund-check]");
    check(rows.length === 3 && !choice("check",2).checked && choice("check",3).checked && choice("check",4).checked &&
      choice("input",3).value === "30" && choice("input",4).value === "10.25", "split-prefill");
    check(left(2) === "30" && left(3) === "10" && left(4) === "20" && difference() === "0", "split-opening-balances");
    return title.textContent;
  }

  await openAuditEditor();
  openAudit();
  await until("split-v0", () => visible($(opener)) && !$("#financeAuditCheck").disabled);
  const english = await open(false);
  await press("Shift+Tab","split-last");
  check(focused(apply), "split-wrap-last");
  await press("Tab","split-first");
  check(focused(cancel), "split-wrap-first");
  await compose(choice("input",4),"split-amount");
  check(visible(dialog) && apply.disabled, "split-ime-invalid");
  await press("Escape","split-dismiss");
  check(!visible(dialog) && focused($(opener)) && !$("#revisionStatus").classList.contains("dirty") &&
    !localDrafts().length, "split-cancel");

  language("zh","文档智能提取","开始提取");
  const chinese = await open(true);
  check(chinese !== english && /[\u4e00-\u9fff]/.test(chinese), "split-title-zh");
  function input(row, amount) {
    const field = choice("input",row);
    accessible(field,"split-input-" + row);
    field.focus();
    field.select();
    check(document.execCommand("insertText",false,amount) && field.value === amount && focused(field), "split-typing");
  }
  click('#refundChoices [data-refund-check="4"]');
  check(apply.disabled && difference() === "10.25" && left(4) === "30.25", "split-uncheck");
  input(3,"25");
  check(left(3) === "15" && difference() === "15.25", "split-partial");
  click('#refundChoices [data-refund-check="2"]');
  // Both invalid assignments sum exactly to the credit. An editor validating
  // the total alone would incorrectly enable write-back in either case.
  for (const [amount,other,reason] of [["15.250","25","币种精度"],["30.01","10.24","剩余金额"]]) {
    input(3,other);
    input(2,amount);
    check(apply.disabled && difference() === "0" && choice("input",2).getAttribute("aria-invalid") === "true" &&
      $("#refundMessage").textContent.includes(reason), "split-invalid");
  }
  input(3,"25");
  input(2,"15.26");
  check(apply.disabled && difference() === "-0.01", "split-excess");
  input(2,"15.24");
  check(apply.disabled && difference() === "0.01", "split-short");
  input(2,"15.25");
  check(!apply.disabled && left(2) === "14.75" && difference() === "0" &&
    choice("input",2).getAttribute("aria-invalid") === "false", "split-balanced");
  click("#refundApply");
  await until("split-applied", () => !visible(dialog) && !visible($("#financeAuditPanel")) &&
    $("#revisionStatus").classList.contains("dirty") && cell().textContent === reference);
  check(focused($("#qualityAudit")), "split-return");
  language("en","Smart Document Extraction","Start extraction");
  click("#revisionSave");
  await until("split-saved", () => $("#revisionStatus").textContent === "Revisions and reviews saved." &&
    $("#revisionHistory").textContent.startsWith("Version 1\n") && !localDrafts().length && !$("#revisionSave").disabled);

  openAudit();
  await until("split-v1", () => visible($("#financeAuditCompare")) && visible($(opener)) &&
    !$("#financeAuditCheck").disabled);
  function verify(snapshot) {
    const summary = $("#financeAuditSummary").textContent;
    check(summary.includes("Data version v1") && summary.includes(snapshot ? "Saved rule snapshot" : "Current rules") &&
      !summary.includes("Includes unsaved edits") && !$("#financeAuditStatus").textContent &&
      $('#financeAuditTotals [data-amount="paid"] dd').textContent === "60", "split-version");
    const entry = Array.from(grid.querySelectorAll("tbody tr")).find(row => row.cells[0].textContent === "7");
    const parts = Array.from(entry.querySelectorAll(".refund-parts li"), item =>
      [item.querySelector("bdi").textContent, ...["before","requested","amount","after"].map(key =>
        item.querySelector('[data-field="' + key + '"]').textContent)]);
    check(entry.textContent.includes(reference) && JSON.stringify(parts) === JSON.stringify([
      ["=A-01","30","15.25","15.25","14.75"], ["B-02","40","25","25","15"]
    ]), "split-recalculated");
  }
  verify(false);
  click("#financeAuditAllocations");
  await until("split-fifo", () => $("#financeAuditAllocations").getAttribute("aria-pressed") === "true" &&
    !$("#financeAuditCheck").disabled);
  const links = Array.from(grid.querySelectorAll("tbody tr"), tr => Array.from(tr.cells, cell => cell.textContent));
  check(JSON.stringify(links) === JSON.stringify([
    ["3","1","14.75","=A-01"], ["4","1","15","B-02"], ["5","1","20.25","C-03"], ["5","2","10","C-03"]
  ]), "split-reallocated");
  select("#financeAuditSource","snapshot");
  await until("split-replay", () => $("#financeAuditSummary").textContent.includes("Saved rule snapshot") &&
    !$("#financeAuditCheck").disabled);
  verify(true);
  check(!grid.querySelector("[data-refund-edit]") && !root.dataset.failure, "split-readonly");
  root.dataset.smoke = "ready";
}
