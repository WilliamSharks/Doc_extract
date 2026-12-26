// The last refund initially consumes C and B. Reassign it to A and B through
// the dialog and verify both receipt balances and the downstream FIFO links.
const editorCase = JSON.parse(atob("__TARGETED__"));
const editorSet = {version:1, name:"Refund editor", rules:[editorCase.rule]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[editorSet], active:editorSet}));

function verifyRefundSplit(reference, expected, label) {
  const entry = Array.from(document.querySelectorAll("#financeAuditScroll tbody tr")).find(row => row.cells[0].textContent === "7");
  const parts = Array.from(entry.querySelectorAll(".refund-parts li"), item =>
    [item.querySelector("bdi").textContent, ...["before","requested","amount","after"].map(key =>
      item.querySelector('[data-field="' + key + '"]').textContent)]);
  check(entry.textContent.includes(reference) && JSON.stringify(parts) === JSON.stringify(expected), label);
}

async function financeEditorFlow(conflict = false) {
  const grid = $("#financeAuditScroll"), dialog = $("#refundEditor");
  const opener = '#financeAuditScroll button[data-refund-edit="6"]';
  const cell = () => $('#docEditor tbody tr[data-qorigin="6"]').cells[editorCase.columns.indexOf(editorCase.rule.refund_ref)];
  const choice = (kind, row) => $('#refundChoices [data-refund-' + kind + '="' + row + '"]');
  const left = row => choice("left", row).textContent;
  const difference = () => $("#refundDifference").textContent;
  const apply = $("#refundApply"), cancel = $("#refundCancel");
  const reference = "=A-01:15.25, B-02:25";
  const search = $("#refundSearch"), filter = $("#refundAvailable"), suggest = $("#refundSuggest");
  const ready = () => visible(dialog) && dialog.getAttribute("aria-busy") === "false";
  const count = () => $("#refundChoices").querySelectorAll("[data-refund-check]").length;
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
    check(filter.checked && !search.value && suggest.textContent.trim() === (zh ? "自动分摊" : "Auto-fill"),
      "split-tools");
    check(count() === 3 && !choice("check",2).checked && choice("check",3).checked && choice("check",4).checked &&
      choice("input",3).value === "30" && choice("input",4).value === "10.25", "split-prefill");
    check(left(2) === "30" && left(3) === "10" && left(4) === "20" && difference() === "0", "split-opening-balances");
    return title.textContent;
  }

  async function fillFirst() {
    accessible(suggest,"split-suggest");
    suggest.focus();
    await press("Enter","split-suggest");
    await until("split-auto", () => ready() && choice("input",2)?.value === "30" && choice("input",3)?.value === "10.25");
    check(!apply.disabled && difference() === "0" && left(2) === "0" && left(3) === "29.75" &&
      !choice("check",4).checked && left(4) === "30.25" && !localDrafts().length, "split-suggested-balances");
  }
  async function tools() {
    // Commit a real IME composition. No search for the transient preedit string may reach HTTP.
    await compose(search,"split-search");
    await until("split-empty", () => ready() && !count() && $("#refundCount").textContent.includes("No matching payments"));
    check(focused(search) && difference() === "0", "split-search-focus");
    search.select();
    check(document.execCommand("insertText",false,"b-02"), "split-search-type");
    await until("split-search-match", () => ready() && count() === 1 && choice("input",3)?.value === "30");
    check(focused(search) && difference() === "0" && left(3) === "10" &&
      $("#refundCount").textContent === "Matching payments: 1 · Selected: 2", "split-hidden-allocation");
    // The only match has 40 available against a refund of 40.25. Do not lose the hidden selection.
    click("#refundSuggest");
    await until("split-insufficient", () => ready() && $("#refundMessage").dataset.error === "1");
    check(choice("input",3).value === "30" && difference() === "0" &&
      $("#refundMessage").textContent.includes("Previous amounts kept."), "split-insufficient-preserved");
    search.focus();
    search.select();
    check(document.execCommand("delete") && search.value === "", "split-search-clear");
    await until("split-all", () => ready() && count() === 3 && choice("input",4)?.value === "10.25");
    await fillFirst();
  }

  async function writeBack(reference) {
    click("#refundApply");
    await until("split-applied", () => !visible(dialog) && !visible($("#financeAuditPanel")) &&
      $("#revisionStatus").classList.contains("dirty") && cell().textContent === reference);
    check(focused($("#qualityAudit")), "split-return");
  }

  await openAuditEditor();
  openAudit();
  await until("split-v0", () => visible($(opener)) && !$("#financeAuditCheck").disabled);
  const english = await open(false);
  if (conflict) {
    const planned = "=A-01:30, B-02:10.25";
    await fillFirst();
    await writeBack(planned);
    return financeConflict({choice, left, count, ready, cell, reference:planned, difference});
  }
  await press("Shift+Tab","split-last");
  check(focused(apply), "split-wrap-last");
  await press("Tab","split-first");
  check(focused(cancel), "split-wrap-first");
  await tools();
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
  await fillFirst();
  click('#refundChoices [data-refund-check="2"]');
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
  await writeBack(reference);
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
    verifyRefundSplit(reference, [
      ["=A-01","30","15.25","15.25","14.75"], ["B-02","40","25","25","15"]
    ], "split-recalculated");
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

// A second writer changes two different cells, without changing the ledger total.
// The three-way merge has zero cell conflicts, but its old split now overdraws A.
async function financeConflict({choice, left, count, ready, cell, reference, difference}) {
  const task_id = revisionTaskId();
  const draftAt = version => {
    const drafts = localDrafts(), item = drafts[0];
    return drafts.length === 1 && item.task_id === task_id && item.version === version &&
      item.changes.length === 1 && item.changes[0].row === 6 && item.changes[0].field === "Original" &&
      item.changes[0].value === reference;
  };
  await until("split-v0-draft", () => draftAt(0));
  const changes = [{row:2, field:"Paid", value:"50.25"}, {row:4, field:"Paid", value:"60.25"}];
  const response = await window.fetch("/results/revisions", {
    method:"POST", headers:{"Content-Type":"application/json"},
    body:JSON.stringify({items:[{task_id, version:0, changes, finance_rules:[editorCase.rule],
      rules_key:localDrafts()[0].rules_key, review_delta:{pending:[2,4], confirmed:[], cleared:[]}}]})
  });
  check(response.ok && (await response.json()).items[0].revision.version === 1 && draftAt(0), "split-second-writer");
  click("#revisionSave");
  await until("split-conflict", () => visible($("#revisionMergePanel")) && !$("#revisionMergeApply").disabled);
  check(!$("#revisionMergeCells .merge-cell") && $("#revisionMergeSummary").textContent.includes("1 other edits") &&
    draftAt(0), "split-no-cell-conflict");
  click("#revisionMergeApply");
  const status = $("#revisionStatus");
  await until("split-rebase", () => status.textContent.includes("Reallocate the refund") &&
    !visible($("#revisionMergePanel")) && draftAt(1) && !$("#revisionSave").disabled);
  const paid = row => $('#docEditor tr[data-qorigin="' + row + '"]').cells[editorCase.columns.indexOf("Paid")].textContent;
  check(cell().textContent === reference && paid(2) === "50.25" && paid(4) === "60.25" &&
    status.classList.contains("dirty"), "split-rebased-values");
  language("zh","文档智能提取","开始提取");
  check(status.textContent.includes("请重新分摊退款"), "split-rebase-zh");
  language("en","Smart Document Extraction","Start extraction");
  const issue = '#qualityIssues [data-qaudit="6"]';
  await until("split-finding", () => visible($(issue)));
  check($(issue).closest(".quality-line").textContent.includes("refund exceeds the referenced payment balance"),
    "split-excess-finding");
  clickConfirmed(issue, "Nothing is saved");
  await until("split-repair", () => visible($("#financeAuditRepair")) && !$("#financeAuditCheck").disabled &&
    !$("#financeAuditVersionNote").textContent);
  check($("#financeAuditRow").value === "7" && $("#financeAuditSummary").textContent.includes("Data version v1") &&
    $("#financeAuditSummary").textContent.includes("Includes unsaved edits") && $("#financeAuditJson").disabled,
    "split-uncorrected");
  click("#financeAuditRepair");
  await until("split-new-balances", () => ready() && count() === 2);
  check(!choice("check",2) && left(3) === "40" && left(4) === "60.25" &&
    difference() === "40.25" && $("#refundApply").disabled, "split-v1-available");
  click("#refundAvailable");
  await until("split-exhausted", () => ready() && count() === 3);
  check(left(2) === "0" && choice("check",2).disabled && choice("input",2).disabled, "split-exhausted-disabled");
  click("#refundAvailable");
  await until("split-filter", () => ready() && count() === 2 && !choice("check",2));
  click("#refundSuggest");
  await until("split-reallocated", () => ready() && difference() === "0" && !$("#refundApply").disabled);
  check(choice("input",3).value === "40" && choice("input",4).value === "0.25" && left(4) === "60" &&
    draftAt(1), "split-repaired-balances");
  click("#refundApply");
  const fixed = "B-02:40, C-03:0.25";
  await until("split-repaired", () => !visible($("#refundEditor")) && cell().textContent === fixed);
  click("#revisionSave");
  await until("split-v2", () => $("#revisionHistory").textContent.startsWith("Version 2\n") &&
    status.textContent === "Revisions and reviews saved." && !localDrafts().length && !$("#revisionSave").disabled);
  openAudit();
  await until("split-v2-breakdown", () => visible($("#financeAuditCompare")) && !$("#financeAuditCheck").disabled &&
    visible($("#financeAuditResult")));
  check($("#financeAuditSummary").textContent.includes("Data version v2") && !$("#financeAuditStatus").textContent &&
    !$("#financeAuditJson").disabled &&
    $('#financeAuditTotals [data-amount="paid"] dd').textContent === "60" && !root.dataset.failure, "split-v2-final");
  verifyRefundSplit(fixed, [
    ["B-02","40","40","40","0"], ["C-03","60.25","0.25","0.25","60"]
  ], "split-v2-applied");

  // Verify the rejected merge never modified the other writer's saved refund.
  select("#financeAuditVersion","1");
  await until("split-v1-history", () => $("#financeAuditSummary").textContent.includes("Data version v1") &&
    !$("#financeAuditCheck").disabled && !$("#financeAuditJson").disabled);
  verifyRefundSplit("C-03=10.25; B-02=30", [
    ["C-03","60.25","10.25","10.25","50"], ["B-02","40","30","30","10"]
  ], "split-v1-preserved");
  root.dataset.smoke = "ready";
}
