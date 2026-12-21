// Python and the incremental editor use the same chronological ledger and expected links.
const reversal = JSON.parse(atob("__REVERSAL__"));
const reversalSet = {version:1, name:"Refunds and repayments", rules:[reversal.rule]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[reversalSet], active:reversalSet}));

async function financeReversalFlow() {
  check(businessRules.engineVersion === reversal.engine, "reversal-client-version");
  await openAuditEditor();
  const {steps, columns, rule, rows, message} = reversal;
  const field = (row, key) => $('#docEditor tbody tr[data-qorigin="' + row + '"]').cells[columns.indexOf(key)];
  const saved = version => $("#revisionHistory").textContent.startsWith("Version " + version + "\n") &&
    !$("#revisionSave").disabled && !localDrafts().length;

  async function edit({change, version}) {
    const [row, key, value] = change;
    const cell = field(row, key);
    cell.focus();
    getSelection().selectAllChildren(cell);
    check(document.execCommand("insertText", false, value) && cell.textContent === value, "reversal-edit-" + version);
    await until("reversal-dirty-" + version, () => $("#revisionStatus").classList.contains("dirty"));
    click("#revisionSave");
    await until("reversal-save-" + version, () => saved(version) &&
      $("#revisionStatus").textContent === "Revisions and reviews saved.");
  }

  async function rollback({rollback:target, version}) {
    click("#revisionDiffToggle");
    await until("reversal-diff", () => visible($("#revisionDiffRollback")) && !$("#revisionDiffRollback").disabled &&
      $("#revisionDiffGrid").querySelectorAll(".diff-change").length === 3);
    select("#revisionDiffTarget", String(target));
    clickConfirmed("#revisionDiffRollback", "from version " + (version-1) + " to version " + target + "?");
    await until("reversal-rollback", () => saved(version) && !visible($("#revisionDiffPanel")) &&
      $("#revisionStatus").textContent === "Rolled back to version " + target + ". Current version " + version + ".");
    check(field(8,"Paid").textContent === steps[target].change[2] &&
      field(7,"Refund").textContent === String(rows[7][columns.indexOf("Refund")]) &&
      field(8,"Date").textContent === rows[8][columns.indexOf("Date")], "reversal-restored-values");
  }

  async function verify(step, snapshot = false) {
    const label = (snapshot ? "replay-" : "reversal-") + step.version;
    // The ledger and version list load independently. The original option exists before the latter arrives.
    await until(label + "-entries", () => visible($("#financeAuditResult")) && !$("#financeAuditCheck").disabled &&
      (!step.version || visible($("#financeAuditCompare"))));
    const summary = $("#financeAuditSummary").textContent;
    check(summary.includes("Data version v" + step.version) && summary.includes(rule.as_of) &&
      summary.includes(snapshot ? "Saved rule snapshot" : "Current rules") &&
      $("#financeAuditEngine").textContent.includes("Calculation engine " + reversal.engine), label + "-version");
    for (const key of ["gross","refund","paid","due","unpaid","overdue"]) {
      check($('#financeAuditTotals [data-amount="' + key + '"] dd')?.textContent === step[key], label + "-" + key);
    }
    check($("#financeAuditStatus").textContent === (step.reason ? message[1] : ""), label + "-finding");
    const grid = $("#financeAuditScroll");
    const entries = grid.querySelectorAll("tbody tr");
    check(entries.length === rows.length && entries[3].cells[4].textContent === "-120" &&
      entries[8].cells[4].textContent.includes("After review date") === (step.version === 3), label + "-cutoff");
    if (step.version === 0) {
      check($("#financeAuditBasis").textContent.includes("Excess credits carry forward to later payments."), "reversal-en");
      language("zh", "文档智能提取", "开始提取");
      check($("#financeAuditStatus").textContent === message[0] &&
        $("#financeAuditTotals").textContent.includes("退款与红冲") &&
        $("#financeAuditBasis").textContent.includes("未抵完的退款结转至后续付款"), "reversal-zh");
      language("en", "Smart Document Extraction", "Start extraction");
    }
    click("#financeAuditAllocations");
    await until(label + "-allocations", () => $("#financeAuditAllocations").getAttribute("aria-pressed") === "true" &&
      !$("#financeAuditCheck").disabled);
    const links = Array.from(grid.querySelectorAll("tbody tr"), tr =>
      Array.from(tr.cells, cell => cell.textContent).join("/"));
    const expected = step.allocations.map(([receipt,plan,amount]) => [receipt+1,plan+1,amount].join("/"));
    check(links.join(",") === expected.join(","), label + "-links");
  }

  for (const step of steps) {
    if (step.change) await edit(step);
    if (step.rollback != null) await rollback(step);
    // Check the browser's incremental finding independently of the server's breakdown.
    const flagged = Array.from($("#qualityIssues").querySelectorAll("[data-qaudit]"))
      .filter(button => button.closest(".quality-line").textContent.includes(message[1]))
      .map(button => Number(button.dataset.qaudit));
    check(flagged.join() === step.issues.map(([row]) => row).join(), "reversal-editor-" + step.version);
    openAudit();
    await verify(step);
    if (step.rollback != null) {
      select("#financeAuditSource", "snapshot");
      await verify(step, true);
      select("#financeAuditVersion", String(step.version - 1));
      await verify(steps[step.version - 1], true);
    }
    click("#financeAuditClose");
  }
  check(saved(steps.at(-1).version) && !root.dataset.failure, "reversal-no-extra-revision");
  root.dataset.smoke = "ready";
}
