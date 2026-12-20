// Start with a saved rule in this isolated profile. The finance scenario covers the rule editor.
const stageKey = "smoke.installments.stage";
if (!sessionStorage.getItem(stageKey)) {
  const active = {version:1, name:"Contract payments", rules:[
    {type:"installments", column:"Contract Total", contract:"Contract No", payment:"Payment",
      as_of:"2026-06-30", tolerance:0}
  ]};
  localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[active], active}));
}

async function financePagesFlow(bytes) {
  const stage = sessionStorage.getItem(stageKey);
  function requestReload(next) {
    // The CDP driver owns navigation. A direct location.reload() could destroy
    // the document in the middle of the driver's next DOM poll.
    check(!root.dataset.reload, "duplicate-reload");
    sessionStorage.setItem(stageKey, next);
    root.dataset.step = "installment-reload-" + next;
    root.dataset.reload = "1";
  }
  const version = n => $("#resultPageVersion").textContent === "Saved version " + n;
  const payment = row => $('[data-page-cell="' + row + ':Payment"]')?.textContent;
  const findings = $("#pageReviewRows");
  const filter = "#pageReviewCode";
  async function review(label, pending, matches) {
    // Wait for a fresh server response. Never click Recheck to repair a stale finding.
    await until(label, () => !$(filter).disabled && $(filter).value === "business" &&
      $("#pageReviewCounts").textContent ===
        `File totals · ${pending} pending · 0 confirmed · ${matches} matching`);
    check(findings.children.length === matches && (matches ?
      findings.textContent.includes("Row 301") &&
      findings.textContent.includes("Payments and outstanding installments do not match the contract total") &&
      !findings.textContent.includes("unpaid balance") :
      $("#pageReviewStatus").textContent === "No reviews match these filters."), label + "-finding");
  }
  async function startReview(pending) {
    const original = window.confirm;
    let prompts = 0;
    try {
      window.confirm = message => {
        check(message === "Send active business rules to this service for checks on these results? " +
          "Saving revisions retains applied financial rules and the review date. No model is called.", "installment-consent");
        prompts++;
        return true;
      };
      click("#resultPageReview");
    } finally {
      window.confirm = original;
    }
    check(prompts === 1, "installment-prompt");
    await until("installment-review", () => !$(filter).disabled && $("#pageReviewCounts").textContent.startsWith("File totals"));
    select(filter, "business");
    await review("installment-balanced", pending, 0);
  }
  async function turn(direction, row, value) {
    click("#resultPage" + direction);
    await until("payment-" + row, () => payment(row) === value && $("#resultPageJump").value === String(1 + row / 10));
  }
  async function save(selector, expected) {
    click(selector);
    await until("installment-save-" + expected, () => version(expected) &&
      !visible($("#revisionMergePanel")) && $("#resultPageSave").disabled && !localDrafts().length);
  }

  if (!stage) {
    const files = new DataTransfer();
    files.items.add(new File([bytes], "installments.xlsx",
      {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
    const input = $("#sourceInputPro");
    input.files = files.files;
    input.dispatchEvent(new Event("change", {bubbles:true}));
    click("#sourceFileListPro [data-load-sheets]");
    const sheet = "#sourceFileListPro [data-source-sheet]";
    await until("installment-sheet", () => visible($(sheet)));
    select(sheet, "0");
    click("#startBtn");
    await waitForParse("installment-parse");
  } else {
    check(performance.getEntriesByType("navigation")[0]?.type === "reload", "installment-reload");
  }
  await until("installment-pages", () => visible($("#resultPageGrid")) && version(stage === "saved" ? 3 : 0));
  check($("#resultPageRange").textContent === "Rows 1–10 / 305 · 31 pages" &&
    $("#resultPageGrid").querySelectorAll("[role=row]").length === 11, "installment-window");

  if (stage === "saved") {
    check(!localDrafts().length && !visible($("#resultPageDraft")), "cleared-installment-draft");
    await startReview(3);
    check(payment(0) === "110", "first-saved-payment");
    await turn("Next", 10, "85");
    await turn("Next", 20, "105");
    check($("#resultPageSave").disabled && !root.dataset.failure, "installment-saved");
    root.dataset.smoke = "ready";
    return;
  }
  const task_id = revisionTaskId();
  function draftMatches() {
    const drafts = localDrafts(), item = drafts[0];
    return drafts.length === 1 && item.task_id === task_id && item.version === 0 &&
      item.rules_key && item.changes.length === 2 && [[0,"110"],[10,"90"]].every(([row,value]) =>
        item.changes.some(c => c.row === row && c.field === "Payment" && c.value === value));
  }
  if (!stage) {
    await startReview(0);
    editCell("0:Payment", "110");
    await turn("Next", 10, "100");
    await review("first-edit-coverage", 2, 1);
    click('#pageReviewRows [data-action="audit"]');
    await until("installment-draft-breakdown", () => visible($("#financeAuditResult")));
    check($("#financeAuditSummary").textContent.includes("Includes unsaved edits") &&
      $("#financeAuditRow").value === "301" && $('[data-amount="paid"] dd').textContent === "310" &&
      $('[data-amount="due"] dd').textContent === "310" && $('[data-amount="unpaid"] dd').textContent === "0",
      "installment-draft-totals");
    editCell("10:Payment", "90");
    await review("second-edit-balanced", 2, 0);
    check(!visible($("#financeAuditPanel")), "installment-invalidated");
    await until("installment-draft", draftMatches);
    return requestReload("restore");
  }

  check(stage === "restore" && draftMatches() && visible($("#resultPageDraft")), "installment-draft-offer");
  click("#resultPageEdit");
  check(payment(0) === "100" && visible($("#revisionDraftBox")), "installment-original");
  click("#revisionDraftRestore");
  await until("installment-restore", () => !visible($("#revisionDraftBox")) &&
    payment(0) === "110" && !$("#resultPageSave").disabled);
  await startReview(2);
  await turn("Next", 10, "90");

  // A second writer changes the same first payment and a third payment on a different page.
  const changes = [{row:0, field:"Payment", value:"115"}, {row:20, field:"Payment", value:"105"}];
  const response = await window.fetch("/results/revisions", {
    method:"POST", headers:{"Content-Type":"application/json", "X-A23-Preview":"1"},
    body:JSON.stringify({items:[{task_id, version:0, changes, rules_key:localDrafts()[0].rules_key,
      review_delta:{pending:[0,20], confirmed:[], cleared:[]}}]})
  });
  check(response.ok && (await response.json()).items[0].revision.version === 1 && version(0), "installment-writer");
  click("#resultPageSave");
  await until("installment-conflict", () => visible($("#revisionMergePanel")));
  const choice = '#revisionMergeCells [data-cell-index="0"][data-choice="local"]';
  check(document.querySelectorAll("#revisionMergeCells .merge-cell").length === 1 && draftMatches() &&
    $("#revisionMergeCells strong").textContent.endsWith("v1 · #1 · Payment") &&
    $(choice).textContent.endsWith('"110"') &&
    $('#revisionMergeCells [data-choice="server"]').textContent.endsWith('"115"'), "installment-conflict-values");
  click(choice);
  await save("#revisionMergeApply", 2);
  await review("merged-coverage", 4, 1);
  click('#pageReviewRows [data-action="locate"]');
  await until("installment-locate", () => payment(300) === "100" &&
    document.activeElement === $('[data-page-cell="300:Contract Total"]'));
  check($('[data-page-cell="300:Payment Status"]').textContent === "Upcoming", "located-future-balance");
  select("#resultPageJump", "3");
  await turn("Go", 20, "105");
  await turn("Prev", 10, "90");
  // Both non-conflicting payments survived. Balance the extra 5 without touching the other writer's payment.
  editCell("10:Payment", "85");
  await review("corrected-installment", 3, 0);
  await save("#resultPageSave", 3);
  await review("saved-installment", 3, 0);
  requestReload("saved");
}
