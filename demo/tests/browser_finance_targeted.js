// A refund must reduce A even though B was the more recent same-day payment.
const targeted = JSON.parse(atob("__TARGETED__"));
const targetedSet = {version:1, name:"Payment references", rules:[targeted.rule]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[targetedSet], active:targetedSet}));

async function financeTargetedFlow() {
  check(businessRules.engineVersion === targeted.engine, "targeted-engine");
  await openAuditEditor();
  openAudit();
  const grid = $("#financeAuditScroll"), basis = $("#financeAuditBasis");
  const rows = () => Array.from(grid.querySelectorAll("tbody tr"), tr =>
    Array.from(tr.cells, cell => cell.textContent));
  await until("targeted-receipts", () => visible($("#financeAuditResult")) && !$("#financeAuditJson").disabled);
  for (const key of ["gross","refund","paid"]) {
    check($('#financeAuditTotals [data-amount="' + key + '"] dd')?.textContent === targeted[key], "targeted-" + key);
  }
  const ledger = new Map(rows().map(row => [Number(row[0])-1,row]));
  check(ledger.size === 7 && !ledger.has(6) && !ledger.has(7) && ledger.get(8).includes("—") &&
    !grid.textContent.includes("FUTURE"), "targeted-isolation");
  for (const [refund,receipt,id] of targeted.refunds) {
    check(ledger.get(receipt).at(-3) === id && ledger.get(refund).at(-2) === id &&
      ledger.get(refund).at(-1) === String(receipt+1), "targeted-ref-" + refund);
  }
  check(basis.textContent.includes("Targeted refunds") && grid.textContent.includes("Original payment row"), "targeted-en");
  language("zh", "文档智能提取", "开始提取");
  check(basis.textContent.includes("定向退款") && grid.textContent.includes("原付款行"), "targeted-zh");
  click("#financeAuditAllocations");
  await until("targeted-links", () => grid.textContent.includes("分摊金额") && !$("#financeAuditJson").disabled);
  const links = targeted.links.map(([payment,plan,amount,id]) => [String(payment+1),String(plan+1),amount,id]);
  check(JSON.stringify(rows()) === JSON.stringify(links), "targeted-link-values");
  for (const ext of ["Json","Csv"]) {
    click("#financeAudit" + ext);
    await waitDownload(ext.toLowerCase());
  }
  language("en", "Smart Document Extraction", "Start extraction");
  click("#financeAuditClose");

  // An unsaved reference to a USD payment cannot offset this CNY refund.
  const row = $('#docEditor tbody tr[data-qorigin="5"]');
  const cell = row.cells[targeted.columns.indexOf(targeted.rule.refund_ref)];
  cell.focus();
  getSelection().selectAllChildren(cell);
  check(document.execCommand("insertText", false, "FX") && cell.textContent === "FX", "targeted-edit");
  await until("targeted-finding", () => $("#qualityIssues").textContent.includes(targeted.message[1]));
  openAudit();
  await until("targeted-invalid-ref", () => visible($("#financeAuditResult")) &&
    $("#financeAuditStatus").textContent === targeted.message[1] && !$("#financeAuditCheck").disabled);
  check($("#financeAuditCsv").disabled && $("#financeAuditJson").disabled &&
    !rows().length && $("#financeAuditSummary").textContent.includes("Includes unsaved edits"), "targeted-no-export");
  language("zh", "文档智能提取", "开始提取");
  check($("#financeAuditStatus").textContent === targeted.message[0], "targeted-finding-zh");
  root.dataset.smoke = "ready";
}
